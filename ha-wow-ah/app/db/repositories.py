"""PostgreSQL repositories: IngestorRepository (write) and MarketReadRepository (read-only)."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow

from app.analytics.arbitrage import analyze_cross_realm_arbitrage
from app.analytics.characters import (
    build_character_action_plans,
    build_knowledge_investment_advice,
)
from app.analytics.commodity_cycles import analyze_commodity_cycles, compute_weekday_seasonality
from app.analytics.crafting import analyze_crafting_and_concentration, rank_profession_trees
from app.analytics.hard_floors import analyze_hard_floors
from app.analytics.next_actions import build_next_actions, classify_recipe_acquisition
from app.analytics.stats import compute_price_distribution, scalar_quantiles
from app.characters.lua_parser import ImportedCharacter
from app.db.pool import DualRolePools
from app.domain.models import Opportunity, ShuffleRuleInput
from app.ingestion.diff_engine import (
    CommodityDiffResult,
    RealmDiffResult,
)

ConnFactory = Callable[[], AbstractAsyncContextManager[AsyncConnection[DictRow]]]
logger = logging.getLogger(__name__)


class IngestorRepository:
    """Write-capable repository bound strictly to the ha_wow_ah_ingestor pool."""

    def __init__(self, pools: DualRolePools) -> None:
        self._pools = pools

    async def get_cursor(self, scope_key: str) -> dict[str, Any] | None:
        async with self._pools.ingestor_conn() as conn:
            row = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.snapshot_cursors WHERE scope_key = %s",
                    (scope_key,),
                )
            ).fetchone()
            return dict(row) if row else None

    async def get_all_cursors(self) -> dict[str, dict[str, Any]]:
        async with self._pools.ingestor_conn() as conn:
            rows = await (await conn.execute("SELECT * FROM wow_ah.snapshot_cursors")).fetchall()
            return {str(r["scope_key"]): dict(r) for r in rows}

    async def mark_cursor_polled(
        self,
        scope_key: str,
        *,
        status: str,
        error_message: str | None = None,
    ) -> None:
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO wow_ah.snapshot_cursors (
                    scope_key, last_polled_at, last_status, error_message
                ) VALUES (%s, now(), %s, %s)
                ON CONFLICT (scope_key) DO UPDATE SET
                    last_polled_at = now(),
                    last_status = EXCLUDED.last_status,
                    error_message = EXCLUDED.error_message
                """,
                (scope_key, status, error_message),
            )

    async def upsert_connected_realms(self, realms: list[dict[str, Any]]) -> int:
        if not realms:
            return 0
        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.executemany(
                """
                INSERT INTO wow_ah.connected_realms (
                    connected_realm_id, region, realm_names, primary_name,
                    locale, population_type, status_type, updated_at
                ) VALUES (
                    %(connected_realm_id)s, %(region)s, %(realm_names)s, %(primary_name)s,
                    %(locale)s, %(population_type)s, %(status_type)s, now()
                )
                ON CONFLICT (connected_realm_id) DO UPDATE SET
                    region = EXCLUDED.region,
                    realm_names = EXCLUDED.realm_names,
                    primary_name = EXCLUDED.primary_name,
                    locale = EXCLUDED.locale,
                    population_type = EXCLUDED.population_type,
                    status_type = EXCLUDED.status_type,
                    updated_at = now()
                """,
                realms,
            )
        return len(realms)

    async def upsert_items(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.executemany(
                """
                INSERT INTO wow_ah.items (
                    item_id, name, quality, item_class, item_subclass, inventory_type,
                    item_level, sell_price_copper, purchase_price_copper,
                    is_stackable, is_commodity, craft_tier, base_item_name, icon_url, updated_at
                ) VALUES (
                    %(item_id)s, %(name)s, %(quality)s, %(item_class)s, %(item_subclass)s,
                    %(inventory_type)s, %(item_level)s, %(sell_price_copper)s,
                    %(purchase_price_copper)s, %(is_stackable)s, %(is_commodity)s,
                    %(craft_tier)s, %(base_item_name)s, %(icon_url)s, now()
                )
                ON CONFLICT (item_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    quality = EXCLUDED.quality,
                    item_class = EXCLUDED.item_class,
                    item_subclass = EXCLUDED.item_subclass,
                    inventory_type = EXCLUDED.inventory_type,
                    item_level = EXCLUDED.item_level,
                    sell_price_copper = EXCLUDED.sell_price_copper,
                    purchase_price_copper = EXCLUDED.purchase_price_copper,
                    is_stackable = EXCLUDED.is_stackable,
                    is_commodity = COALESCE(
                        wow_ah.items.is_commodity, FALSE
                    ) OR EXCLUDED.is_commodity,
                    craft_tier = COALESCE(EXCLUDED.craft_tier, wow_ah.items.craft_tier),
                    base_item_name = COALESCE(
                        EXCLUDED.base_item_name, wow_ah.items.base_item_name
                    ),
                    icon_url = COALESCE(NULLIF(EXCLUDED.icon_url, ''), wow_ah.items.icon_url),
                    updated_at = now()
                """,
                items,
            )
        return len(items)

    async def upsert_recipes(
        self,
        recipes: list[dict[str, Any]],
        reagents: list[dict[str, Any]],
    ) -> int:
        if not recipes:
            return 0
        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.executemany(
                """
                INSERT INTO wow_ah.recipes (
                    recipe_id, profession_id, profession_name, skill_tier_id, skill_tier_name,
                    name, crafted_item_id, crafted_item_id_r1, crafted_item_id_r2,
                    crafted_item_id_r3, crafted_qty_min, crafted_qty_max, concentration_cost,
                    has_unquantified_slots, unquantified_slot_names, updated_at
                ) VALUES (
                    %(recipe_id)s, %(profession_id)s, %(profession_name)s, %(skill_tier_id)s,
                    %(skill_tier_name)s, %(name)s, %(crafted_item_id)s, %(crafted_item_id_r1)s,
                    %(crafted_item_id_r2)s, %(crafted_item_id_r3)s, %(crafted_qty_min)s,
                    %(crafted_qty_max)s, %(concentration_cost)s,
                    %(has_unquantified_slots)s, %(unquantified_slot_names)s, now()
                )
                ON CONFLICT (recipe_id) DO UPDATE SET
                    profession_id = EXCLUDED.profession_id,
                    profession_name = EXCLUDED.profession_name,
                    skill_tier_id = EXCLUDED.skill_tier_id,
                    skill_tier_name = EXCLUDED.skill_tier_name,
                    name = EXCLUDED.name,
                    crafted_item_id = COALESCE(
                        EXCLUDED.crafted_item_id, wow_ah.recipes.crafted_item_id
                    ),
                    crafted_item_id_r1 = COALESCE(
                        EXCLUDED.crafted_item_id_r1, wow_ah.recipes.crafted_item_id_r1
                    ),
                    crafted_item_id_r2 = COALESCE(
                        EXCLUDED.crafted_item_id_r2, wow_ah.recipes.crafted_item_id_r2
                    ),
                    crafted_item_id_r3 = COALESCE(
                        EXCLUDED.crafted_item_id_r3, wow_ah.recipes.crafted_item_id_r3
                    ),
                    crafted_qty_min = EXCLUDED.crafted_qty_min,
                    crafted_qty_max = EXCLUDED.crafted_qty_max,
                    concentration_cost = COALESCE(
                        EXCLUDED.concentration_cost, wow_ah.recipes.concentration_cost
                    ),
                    has_unquantified_slots = EXCLUDED.has_unquantified_slots,
                    unquantified_slot_names = EXCLUDED.unquantified_slot_names,
                    updated_at = now()
                """,
                recipes,
            )
            if reagents:
                recipe_ids = sorted({int(r["recipe_id"]) for r in reagents})
                await cur.execute(
                    "DELETE FROM wow_ah.recipe_reagents WHERE recipe_id = ANY(%s)",
                    (recipe_ids,),
                )
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.recipe_reagents (
                        recipe_id, item_id, quantity, is_optional
                    ) VALUES (%(recipe_id)s, %(item_id)s, %(quantity)s, %(is_optional)s)
                    ON CONFLICT (recipe_id, item_id) DO UPDATE SET
                        quantity = EXCLUDED.quantity,
                        is_optional = EXCLUDED.is_optional
                    """,
                    reagents,
                )
        return len(recipes)

    async def reconcile_craft_tiers_and_recipes(self) -> dict[str, int]:
        """Infer consecutive-ID commodity quality tiers (2-tier Midnight & 3-tier TWW/DF)
        and link recipes whose crafted_item_id was omitted by Blizzard's static API.
        """
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            rows = await (
                await conn.execute(
                    """
                    SELECT i.item_id, i.name, i.item_class, i.item_subclass, i.item_level
                    FROM wow_ah.items i
                    WHERE i.quality != 'UNKNOWN'
                      AND (i.is_commodity OR i.is_stackable)
                      AND i.craft_tier IS NULL
                    ORDER BY i.name, i.item_class, i.item_subclass, i.item_id
                    """
                )
            ).fetchall()

            groups: dict[tuple[str, str, str], list[tuple[int, int]]] = defaultdict(list)
            for r in rows:
                key = (
                    str(r["name"]),
                    str(r["item_class"]),
                    str(r["item_subclass"]),
                )
                groups[key].append((int(r["item_id"]), int(r["item_level"])))

            # Identify strictly consecutive item_id runs of length 2 (Midnight) or 3 (DF/TWW)
            # within a <=30 item-level band (Midnight flasks/potions use ilvl 278 vs 295 and
            # reversed item_ids; enchants use 580 vs 595!). Sort each run by (ilvl ASC, id ASC)
            # so T1 is always the lower item_level and T2/T3 are the higher item_level!
            tier_updates: list[tuple[int, str, int]] = []
            for (name, _cls, _sub), pairs in groups.items():
                if len(pairs) < 2:
                    continue
                runs: list[list[tuple[int, int]]] = [[pairs[0]]]
                for pair in pairs[1:]:
                    if pair[0] == runs[-1][-1][0] + 1:
                        runs[-1].append(pair)
                    else:
                        runs.append([pair])
                for run in runs:
                    if len(run) in (2, 3):
                        ilvls = [ilvl for _, ilvl in run]
                        if max(ilvls) - min(ilvls) <= 30:
                            ordered = sorted(run, key=lambda p: (p[1], p[0]))
                            for tier_idx, (iid, _ilvl) in enumerate(ordered, start=1):
                                tier_updates.append((tier_idx, name, iid))

            if tier_updates:
                async with conn.cursor() as cur:
                    await cur.executemany(
                        """
                        UPDATE wow_ah.items
                        SET craft_tier = %s, base_item_name = %s
                        WHERE item_id = %s AND craft_tier IS NULL
                        """,
                        tier_updates,
                    )

            # Link recipes with missing crafted outputs to matching tiered items by base_item_name
            cur_link_tiered = await conn.execute(
                """
                WITH ranked AS (
                    SELECT
                        lower(base_item_name) AS norm_name,
                        MAX(item_id) FILTER (WHERE craft_tier = 1) AS r1_id,
                        MAX(item_id) FILTER (WHERE craft_tier = 2) AS r2_id,
                        MAX(item_id) FILTER (WHERE craft_tier = 3) AS r3_id
                    FROM wow_ah.items
                    WHERE base_item_name IS NOT NULL AND craft_tier IS NOT NULL
                    GROUP BY lower(base_item_name)
                )
                UPDATE wow_ah.recipes rec
                SET
                    crafted_item_id = COALESCE(rec.crafted_item_id, rk.r1_id, rk.r2_id),
                    crafted_item_id_r1 = COALESCE(rec.crafted_item_id_r1, rk.r1_id),
                    crafted_item_id_r2 = COALESCE(rec.crafted_item_id_r2, rk.r2_id),
                    crafted_item_id_r3 = COALESCE(rec.crafted_item_id_r3, rk.r3_id)
                FROM ranked rk
                WHERE lower(rec.name) = rk.norm_name
                  AND (
                      (rk.r1_id IS NOT NULL AND rec.crafted_item_id_r1 IS NULL)
                      OR (rk.r2_id IS NOT NULL AND rec.crafted_item_id_r2 IS NULL)
                      OR (rk.r3_id IS NOT NULL AND rec.crafted_item_id_r3 IS NULL)
                  )
                """
            )

            # Also link untiered recipes with NULL crafted_item_id where item name is unique
            cur_link_single = await conn.execute(
                """
                WITH unique_items AS (
                    SELECT lower(name) AS norm_name, MAX(item_id) AS item_id
                    FROM wow_ah.items
                    WHERE quality != 'UNKNOWN' AND craft_tier IS NULL
                    GROUP BY lower(name)
                    HAVING COUNT(*) = 1
                )
                UPDATE wow_ah.recipes rec
                SET crafted_item_id = ui.item_id
                FROM unique_items ui
                WHERE lower(rec.name) = ui.norm_name
                  AND rec.crafted_item_id IS NULL
                  AND rec.crafted_item_id_r1 IS NULL
                """
            )

            # Also link matching Recipe/Formula/Design/Pattern/Plans/Technique scroll items
            cur_link_scrolls = await conn.execute(
                """
                WITH scroll_items AS (
                    SELECT
                        lower(
                            regexp_replace(
                                name,
                                '^(Recipe|Formula|Design|Pattern|Plans|Technique|Schematic):\\s*',
                                ''
                            )
                        ) AS norm_name,
                        MAX(item_id) AS scroll_item_id
                    FROM wow_ah.items
                    WHERE item_class = 'Recipe'
                    GROUP BY 1
                )
                UPDATE wow_ah.recipes rec
                SET recipe_scroll_item_id = si.scroll_item_id
                FROM scroll_items si
                WHERE lower(rec.name) = si.norm_name
                  AND rec.recipe_scroll_item_id IS NULL
                """
            )

            return {
                "items_tiered": len(tier_updates),
                "tiered_recipes_linked": int(cur_link_tiered.rowcount or 0),
                "single_recipes_linked": int(cur_link_single.rowcount or 0),
                "scrolls_linked": int(cur_link_scrolls.rowcount or 0),
            }

    async def import_companion_characters(
        self, characters: list[ImportedCharacter]
    ) -> dict[str, int]:
        """Persist imported HaWowAhCompanion characters, live Conc, KP trees & exact schematics."""
        import json

        prof_count = 0
        recipe_count = 0
        node_count = 0
        schematic_upgraded = 0

        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            for ch in characters:
                await cur.execute(
                    "SELECT last_import_at FROM wow_ah.characters WHERE character_key = %s",
                    (ch.character_key,),
                )
                existing_row = await cur.fetchone()
                if (
                    existing_row is not None
                    and existing_row["last_import_at"] is not None
                    and existing_row["last_import_at"] > ch.updated_at
                ):
                    # Stale snapshot from another PC/account backup — do not clobber newer state.
                    continue

                await cur.execute(
                    """
                    INSERT INTO wow_ah.characters (
                        character_key, name, realm, region, class_name, level, last_import_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (character_key) DO UPDATE SET
                        name = EXCLUDED.name,
                        realm = EXCLUDED.realm,
                        region = EXCLUDED.region,
                        class_name = EXCLUDED.class_name,
                        level = EXCLUDED.level,
                        last_import_at = EXCLUDED.last_import_at
                    """,
                    (
                        ch.character_key,
                        ch.name,
                        ch.realm,
                        ch.region,
                        ch.class_name,
                        ch.level,
                        ch.updated_at,
                    ),
                )

                for prof in ch.professions:
                    prof_count += 1
                    await cur.execute(
                        """
                        INSERT INTO wow_ah.character_professions (
                            character_key, skill_line_id, profession_name, skill_tier_name,
                            skill_level, max_skill_level, skill_modifier,
                            concentration_qty, concentration_max, recharge_cycle_ms,
                            recharge_amount, concentration_captured_at,
                            unspent_kp, resourcefulness_pct, multicraft_pct, ingenuity_pct,
                            updated_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()
                        )
                        ON CONFLICT (character_key, skill_line_id) DO UPDATE SET
                            profession_name = EXCLUDED.profession_name,
                            skill_tier_name = EXCLUDED.skill_tier_name,
                            skill_level = EXCLUDED.skill_level,
                            max_skill_level = EXCLUDED.max_skill_level,
                            skill_modifier = EXCLUDED.skill_modifier,
                            concentration_qty = COALESCE(
                                EXCLUDED.concentration_qty,
                                wow_ah.character_professions.concentration_qty
                            ),
                            concentration_max = EXCLUDED.concentration_max,
                            recharge_cycle_ms = EXCLUDED.recharge_cycle_ms,
                            recharge_amount = EXCLUDED.recharge_amount,
                            concentration_captured_at = COALESCE(
                                EXCLUDED.concentration_captured_at,
                                wow_ah.character_professions.concentration_captured_at
                            ),
                            unspent_kp = EXCLUDED.unspent_kp,
                            resourcefulness_pct = EXCLUDED.resourcefulness_pct,
                            multicraft_pct = EXCLUDED.multicraft_pct,
                            ingenuity_pct = EXCLUDED.ingenuity_pct,
                            updated_at = now()
                        """,
                        (
                            ch.character_key,
                            prof.skill_line_id,
                            prof.profession_name,
                            prof.skill_tier_name,
                            prof.skill_level,
                            prof.max_skill_level,
                            prof.skill_modifier,
                            prof.concentration_qty,
                            prof.concentration_max,
                            prof.recharge_cycle_ms,
                            prof.recharge_amount,
                            prof.concentration_captured_at,
                            prof.unspent_kp,
                            prof.resourcefulness_pct,
                            prof.multicraft_pct,
                            prof.ingenuity_pct,
                        ),
                    )

                    if prof.recipes:
                        await cur.execute(
                            "DELETE FROM wow_ah.character_recipes "
                            "WHERE character_key = %s AND skill_line_id = %s",
                            (ch.character_key, prof.skill_line_id),
                        )
                        await cur.executemany(
                            """
                            INSERT INTO wow_ah.character_recipes (
                                character_key, skill_line_id, recipe_id, learned,
                                exact_conc_cost, skill, difficulty, updated_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                            """,
                            [
                                (
                                    ch.character_key,
                                    prof.skill_line_id,
                                    rec.recipe_id,
                                    rec.learned,
                                    rec.concentration_cost,
                                    rec.skill,
                                    rec.difficulty,
                                )
                                for rec in prof.recipes
                            ],
                        )
                        recipe_count += len(prof.recipes)

                        # Upgrade global wow_ah.recipes + exact schematics from in-game Lua API!
                        for rec in prof.recipes:
                            req_slots = [s for s in rec.slots if s.required]
                            has_exact_slots = len(req_slots) > 0
                            acq_kind, acq_diff, _ = classify_recipe_acquisition(
                                source_text=rec.source_text
                            )
                            await cur.execute(
                                """
                                INSERT INTO wow_ah.recipes (
                                    recipe_id, profession_id, profession_name, skill_tier_id,
                                    skill_tier_name, name, crafted_item_id,
                                    crafted_qty_min, crafted_qty_max, concentration_cost,
                                    has_unquantified_slots, unquantified_slot_names,
                                    source_text, acquisition_kind, acquisition_difficulty,
                                    updated_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '{}',
                                    %s, %s, %s, now()
                                )
                                ON CONFLICT (recipe_id) DO UPDATE SET
                                    crafted_item_id = COALESCE(
                                        NULLIF(EXCLUDED.crafted_item_id, 0),
                                        wow_ah.recipes.crafted_item_id
                                    ),
                                    crafted_qty_min = EXCLUDED.crafted_qty_min,
                                    crafted_qty_max = EXCLUDED.crafted_qty_max,
                                    concentration_cost = COALESCE(
                                        NULLIF(EXCLUDED.concentration_cost, 0),
                                        wow_ah.recipes.concentration_cost
                                    ),
                                    has_unquantified_slots = CASE
                                        WHEN %s THEN FALSE
                                        ELSE wow_ah.recipes.has_unquantified_slots
                                    END,
                                    source_text = CASE
                                        WHEN EXCLUDED.source_text != '' THEN EXCLUDED.source_text
                                        ELSE wow_ah.recipes.source_text
                                    END,
                                    acquisition_kind = CASE
                                        WHEN EXCLUDED.source_text != ''
                                        THEN EXCLUDED.acquisition_kind
                                        ELSE wow_ah.recipes.acquisition_kind
                                    END,
                                    acquisition_difficulty = CASE
                                        WHEN EXCLUDED.source_text != ''
                                        THEN EXCLUDED.acquisition_difficulty
                                        ELSE wow_ah.recipes.acquisition_difficulty
                                    END,
                                    updated_at = now()
                                """,
                                (
                                    rec.recipe_id,
                                    prof.skill_line_id,
                                    prof.profession_name,
                                    prof.skill_line_id,
                                    prof.skill_tier_name,
                                    rec.name,
                                    rec.output_item_id or None,
                                    rec.quantity_min,
                                    rec.quantity_max,
                                    rec.concentration_cost or None,
                                    not has_exact_slots,
                                    rec.source_text,
                                    acq_kind,
                                    acq_diff,
                                    has_exact_slots,
                                ),
                            )
                            if has_exact_slots:
                                schematic_upgraded += 1
                                await cur.execute(
                                    "DELETE FROM wow_ah.recipe_slot_reagents WHERE recipe_id = %s",
                                    (rec.recipe_id,),
                                )
                                await cur.executemany(
                                    """
                                    INSERT INTO wow_ah.recipe_slot_reagents (
                                        recipe_id, slot_index, required, quantity_required,
                                        slot_name, candidate_item_ids, updated_at
                                    ) VALUES (%s, %s, %s, %s, %s, %s, now())
                                    """,
                                    [
                                        (
                                            rec.recipe_id,
                                            s.slot_index,
                                            s.required,
                                            s.quantity_required,
                                            s.slot_name,
                                            s.candidate_item_ids,
                                        )
                                        for s in rec.slots
                                    ],
                                )
                                # Populate exact wow_ah.recipe_reagents using lowest-tier candidate
                                # per required slot so Standard Crafting has 100% exact quantities!
                                reag_qty_map: dict[int, int] = defaultdict(int)
                                for s in req_slots:
                                    if s.candidate_item_ids:
                                        reag_qty_map[min(s.candidate_item_ids)] += (
                                            s.quantity_required
                                        )
                                if reag_qty_map:
                                    await cur.execute(
                                        "DELETE FROM wow_ah.recipe_reagents WHERE recipe_id = %s",
                                        (rec.recipe_id,),
                                    )
                                    await cur.executemany(
                                        """
                                        INSERT INTO wow_ah.recipe_reagents (
                                            recipe_id, item_id, quantity, is_optional
                                        ) VALUES (%s, %s, %s, FALSE)
                                        """,
                                        [
                                            (rec.recipe_id, iid, q)
                                            for iid, q in reag_qty_map.items()
                                        ],
                                    )

                    if prof.spec_nodes:
                        await cur.execute(
                            "DELETE FROM wow_ah.character_spec_nodes "
                            "WHERE character_key = %s AND skill_line_id = %s",
                            (ch.character_key, prof.skill_line_id),
                        )
                        await cur.executemany(
                            """
                            INSERT INTO wow_ah.character_spec_nodes (
                                character_key, skill_line_id, tab_id, tab_name, node_id,
                                parent_node_id, name, description, current_rank, max_rank,
                                is_unlocked, perks_json, updated_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now())
                            """,
                            [
                                (
                                    ch.character_key,
                                    prof.skill_line_id,
                                    nd.tab_id,
                                    nd.tab_name,
                                    nd.node_id,
                                    nd.parent_node_id,
                                    nd.name,
                                    nd.description,
                                    nd.current_rank,
                                    nd.max_rank,
                                    nd.is_unlocked,
                                    json.dumps([p.model_dump() for p in nd.perks]),
                                )
                                for nd in prof.spec_nodes
                            ],
                        )
                        node_count += len(prof.spec_nodes)

        reconciled = await self.reconcile_craft_tiers_and_recipes()
        return {
            "characters_imported": len(characters),
            "professions_imported": prof_count,
            "recipes_imported": recipe_count,
            "spec_nodes_imported": node_count,
            "schematics_upgraded": schematic_upgraded,
            "tiered_recipes_linked": reconciled["tiered_recipes_linked"],
        }

    async def upsert_shuffle_rule(self, rule: ShuffleRuleInput) -> None:
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO wow_ah.shuffle_rules (
                    slug, name, rule_type, input_item_id, input_qty,
                    output_item_id, output_qty, fixed_vendor_copper,
                    extra_copper_cost, notes, enabled, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (slug) DO UPDATE SET
                    name = EXCLUDED.name,
                    rule_type = EXCLUDED.rule_type,
                    input_item_id = EXCLUDED.input_item_id,
                    input_qty = EXCLUDED.input_qty,
                    output_item_id = EXCLUDED.output_item_id,
                    output_qty = EXCLUDED.output_qty,
                    fixed_vendor_copper = EXCLUDED.fixed_vendor_copper,
                    extra_copper_cost = EXCLUDED.extra_copper_cost,
                    notes = EXCLUDED.notes,
                    enabled = EXCLUDED.enabled,
                    updated_at = now()
                """,
                (
                    rule.slug,
                    rule.name,
                    rule.rule_type,
                    rule.input_item_id,
                    rule.input_qty,
                    rule.output_item_id,
                    rule.output_qty,
                    rule.fixed_vendor_copper,
                    rule.extra_copper_cost,
                    rule.notes,
                    rule.enabled,
                ),
            )

    async def delete_shuffle_rule(self, slug: str) -> None:
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            await conn.execute("DELETE FROM wow_ah.shuffle_rules WHERE slug = %s", (slug,))

    async def record_commodity_snapshot(
        self,
        diff: CommodityDiffResult,
        *,
        last_modified: datetime | None,
        last_modified_raw: str | None,
    ) -> None:
        hourly_params = [
            (
                r.bucket_at,
                r.item_id,
                r.listing_count,
                r.total_qty,
                r.min_copper,
                r.p10_copper,
                r.p25_copper,
                r.p50_copper,
                r.p75_copper,
                r.p90_copper,
                r.depth_5pct_qty,
                r.depth_10pct_qty,
                r.cost_buy_10_copper,
                r.cost_buy_100_copper,
                r.cost_buy_1000_copper,
                r.hhi_concentration,
                r.has_prev_snapshot,
                r.t1_sales_count,
                r.t1_units_sold,
                r.t1_min_copper,
                r.t1_p50_copper,
                r.t1_max_copper,
                r.t2_clearing_count,
                r.t2_units_cleared,
                r.t2_p50_copper,
                r.t3_disappeared_count,
                r.t3_disappeared_units,
                r.cancel_repost_count,
                r.t4_short_expired_count,
            )
            for r in diff.hourly_rows
        ]
        latest_params = [
            (
                r.item_id,
                r.bucket_at,
                r.listing_count,
                r.total_qty,
                r.min_copper,
                r.p10_copper,
                r.p25_copper,
                r.p50_copper,
                r.p75_copper,
                r.p90_copper,
                r.depth_5pct_qty,
                r.depth_10pct_qty,
                r.cost_buy_10_copper,
                r.cost_buy_100_copper,
                r.cost_buy_1000_copper,
                r.hhi_concentration,
            )
            for r in diff.hourly_rows
        ]
        proven_params = [
            (p.bucket_at, p.item_id, p.unit_price_copper, p.trade_count, p.units_sold)
            for p in diff.proven_sales
        ]

        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            if hourly_params:
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.commodity_hourly_stats (
                        bucket_at, item_id, listing_count, total_qty,
                        min_copper, p10_copper, p25_copper, p50_copper, p75_copper, p90_copper,
                        depth_5pct_qty, depth_10pct_qty,
                        cost_buy_10_copper, cost_buy_100_copper, cost_buy_1000_copper,
                        hhi_concentration, has_prev_snapshot,
                        t1_sales_count, t1_units_sold,
                        t1_min_copper, t1_p50_copper, t1_max_copper,
                        t2_clearing_count, t2_units_cleared, t2_p50_copper,
                        t3_disappeared_count, t3_disappeared_units,
                        cancel_repost_count, t4_short_expired_count
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (bucket_at, item_id) DO UPDATE SET
                        listing_count = EXCLUDED.listing_count,
                        total_qty = EXCLUDED.total_qty,
                        min_copper = EXCLUDED.min_copper,
                        p10_copper = EXCLUDED.p10_copper,
                        p25_copper = EXCLUDED.p25_copper,
                        p50_copper = EXCLUDED.p50_copper,
                        p75_copper = EXCLUDED.p75_copper,
                        p90_copper = EXCLUDED.p90_copper,
                        depth_5pct_qty = EXCLUDED.depth_5pct_qty,
                        depth_10pct_qty = EXCLUDED.depth_10pct_qty,
                        cost_buy_10_copper = EXCLUDED.cost_buy_10_copper,
                        cost_buy_100_copper = EXCLUDED.cost_buy_100_copper,
                        cost_buy_1000_copper = EXCLUDED.cost_buy_1000_copper,
                        hhi_concentration = EXCLUDED.hhi_concentration,
                        has_prev_snapshot = EXCLUDED.has_prev_snapshot,
                        t1_sales_count = EXCLUDED.t1_sales_count,
                        t1_units_sold = EXCLUDED.t1_units_sold,
                        t1_min_copper = EXCLUDED.t1_min_copper,
                        t1_p50_copper = EXCLUDED.t1_p50_copper,
                        t1_max_copper = EXCLUDED.t1_max_copper,
                        t2_clearing_count = EXCLUDED.t2_clearing_count,
                        t2_units_cleared = EXCLUDED.t2_units_cleared,
                        t2_p50_copper = EXCLUDED.t2_p50_copper,
                        t3_disappeared_count = EXCLUDED.t3_disappeared_count,
                        t3_disappeared_units = EXCLUDED.t3_disappeared_units,
                        cancel_repost_count = EXCLUDED.cancel_repost_count,
                        t4_short_expired_count = EXCLUDED.t4_short_expired_count
                    """,
                    hourly_params,
                )
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.commodity_latest (
                        item_id, bucket_at, listing_count, total_qty,
                        min_copper, p10_copper, p25_copper, p50_copper, p75_copper, p90_copper,
                        depth_5pct_qty, depth_10pct_qty,
                        cost_buy_10_copper, cost_buy_100_copper, cost_buy_1000_copper,
                        hhi_concentration
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (item_id) DO UPDATE SET
                        bucket_at = EXCLUDED.bucket_at,
                        listing_count = EXCLUDED.listing_count,
                        total_qty = EXCLUDED.total_qty,
                        min_copper = EXCLUDED.min_copper,
                        p10_copper = EXCLUDED.p10_copper,
                        p25_copper = EXCLUDED.p25_copper,
                        p50_copper = EXCLUDED.p50_copper,
                        p75_copper = EXCLUDED.p75_copper,
                        p90_copper = EXCLUDED.p90_copper,
                        depth_5pct_qty = EXCLUDED.depth_5pct_qty,
                        depth_10pct_qty = EXCLUDED.depth_10pct_qty,
                        cost_buy_10_copper = EXCLUDED.cost_buy_10_copper,
                        cost_buy_100_copper = EXCLUDED.cost_buy_100_copper,
                        cost_buy_1000_copper = EXCLUDED.cost_buy_1000_copper,
                        hhi_concentration = EXCLUDED.hhi_concentration
                    """,
                    latest_params,
                )
            if proven_params:
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.commodity_proven_sales (
                        bucket_at, item_id, unit_price_copper, trade_count, units_sold
                    ) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (bucket_at, item_id, unit_price_copper) DO UPDATE SET
                        trade_count = EXCLUDED.trade_count,
                        units_sold = EXCLUDED.units_sold
                    """,
                    proven_params,
                )
            await cur.execute(
                """
                INSERT INTO wow_ah.snapshot_cursors (
                    scope_key, last_modified, last_modified_raw, last_polled_at,
                    last_ingested_at, last_status, auctions_seen,
                    t1_proven_sales, t1_proven_units, error_message
                ) VALUES ('commodities', %s, %s, now(), now(), 'ok', %s, %s, %s, NULL)
                ON CONFLICT (scope_key) DO UPDATE SET
                    last_modified = EXCLUDED.last_modified,
                    last_modified_raw = EXCLUDED.last_modified_raw,
                    last_polled_at = now(),
                    last_ingested_at = now(),
                    last_status = 'ok',
                    auctions_seen = EXCLUDED.auctions_seen,
                    t1_proven_sales = EXCLUDED.t1_proven_sales,
                    t1_proven_units = EXCLUDED.t1_proven_units,
                    error_message = NULL
                """,
                (
                    last_modified,
                    last_modified_raw,
                    diff.total_auctions,
                    diff.total_t1_sales,
                    diff.total_t1_units,
                ),
            )

    async def record_realm_snapshot(
        self,
        connected_realm_id: int,
        diff: RealmDiffResult,
        *,
        last_modified: datetime | None,
        last_modified_raw: str | None,
    ) -> None:
        scope_key = f"realm:{connected_realm_id}"
        params = [
            (
                r.connected_realm_id,
                r.item_id,
                r.variant_key,
                r.bucket_at,
                r.min_buyout_copper,
                r.p50_buyout_copper,
                r.listing_count,
                r.total_qty,
                r.cheapest_auction_id,
                r.min_time_left,
                r.t3_disappeared_last_hour,
                r.cancel_repost_last_hour,
                r.depth_10pct_qty,
                r.avg_buy_10pct_copper,
            )
            for r in diff.current_rows
        ]
        disappearance_params = [
            (
                d.bucket_at,
                d.connected_realm_id,
                d.item_id,
                d.variant_key,
                d.buyout_copper,
                d.disappeared_count,
                d.listed_hours_p50,
                d.tracked_from_post,
            )
            for d in diff.disappearances
        ]
        async with self._pools.ingestor_conn() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM wow_ah.realm_item_current WHERE connected_realm_id = %s",
                (connected_realm_id,),
            )
            if params:
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.realm_item_current (
                        connected_realm_id, item_id, variant_key, bucket_at,
                        min_buyout_copper, p50_buyout_copper, listing_count, total_qty,
                        cheapest_auction_id, min_time_left,
                        t3_disappeared_last_hour, cancel_repost_last_hour,
                        depth_10pct_qty, avg_buy_10pct_copper
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    params,
                )
            if disappearance_params:
                await cur.executemany(
                    """
                    INSERT INTO wow_ah.realm_disappearances (
                        bucket_at, connected_realm_id, item_id, variant_key,
                        buyout_copper, disappeared_count, listed_hours_p50, tracked_from_post
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (
                        bucket_at, connected_realm_id, item_id, variant_key, buyout_copper
                    ) DO UPDATE SET
                        disappeared_count = EXCLUDED.disappeared_count,
                        listed_hours_p50 = COALESCE(
                            EXCLUDED.listed_hours_p50,
                            wow_ah.realm_disappearances.listed_hours_p50
                        ),
                        tracked_from_post = (
                            wow_ah.realm_disappearances.tracked_from_post
                            OR EXCLUDED.tracked_from_post
                        )
                    """,
                    disappearance_params,
                )
            await cur.execute(
                """
                INSERT INTO wow_ah.snapshot_cursors (
                    scope_key, last_modified, last_modified_raw, last_polled_at,
                    last_ingested_at, last_status, auctions_seen,
                    t1_proven_sales, t1_proven_units, error_message
                ) VALUES (%s, %s, %s, now(), now(), 'ok', %s, 0, 0, NULL)
                ON CONFLICT (scope_key) DO UPDATE SET
                    last_modified = EXCLUDED.last_modified,
                    last_modified_raw = EXCLUDED.last_modified_raw,
                    last_polled_at = now(),
                    last_ingested_at = now(),
                    last_status = 'ok',
                    auctions_seen = EXCLUDED.auctions_seen,
                    error_message = NULL
                """,
                (scope_key, last_modified, last_modified_raw, diff.total_auctions),
            )

    async def rollup_eu_realm_hourly(self, bucket_at: datetime) -> int:
        """Aggregate realm_item_current across all EU realms into realm_item_eu_hourly."""
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            cur = await conn.execute(
                """
                INSERT INTO wow_ah.realm_item_eu_hourly (
                    bucket_at, item_id, variant_key, realm_count, total_listings,
                    eu_min_copper, p10_realm_min_copper, p25_realm_min_copper,
                    p50_realm_min_copper, p75_realm_min_copper, p90_realm_min_copper,
                    cheapest_realm_id, t3_disappeared_count, cancel_repost_count
                )
                SELECT
                    %s AS bucket_at,
                    c.item_id,
                    c.norm_vkey AS variant_key,
                    COUNT(DISTINCT c.connected_realm_id)::INTEGER AS realm_count,
                    SUM(c.listing_count)::INTEGER AS total_listings,
                    MIN(c.min_buyout_copper) AS eu_min_copper,
                    percentile_disc(0.10) WITHIN GROUP (ORDER BY c.min_buyout_copper),
                    percentile_disc(0.25) WITHIN GROUP (ORDER BY c.min_buyout_copper),
                    percentile_disc(0.50) WITHIN GROUP (ORDER BY c.min_buyout_copper),
                    percentile_disc(0.75) WITHIN GROUP (ORDER BY c.min_buyout_copper),
                    percentile_disc(0.90) WITHIN GROUP (ORDER BY c.min_buyout_copper),
                    (ARRAY_AGG(c.connected_realm_id ORDER BY c.min_buyout_copper ASC))[1],
                    SUM(c.t3_disappeared_last_hour)::INTEGER,
                    SUM(c.cancel_repost_last_hour)::INTEGER
                FROM (
                    SELECT
                        connected_realm_id,
                        item_id,
                        CASE
                            WHEN starts_with(variant_key, 'm42:') OR starts_with(variant_key, 'm9:')
                            THEN 'base'
                            ELSE variant_key
                        END AS norm_vkey,
                        MIN(min_buyout_copper) AS min_buyout_copper,
                        SUM(listing_count)::INTEGER AS listing_count,
                        SUM(t3_disappeared_last_hour)::INTEGER AS t3_disappeared_last_hour,
                        SUM(cancel_repost_last_hour)::INTEGER AS cancel_repost_last_hour
                    FROM wow_ah.realm_item_current
                    WHERE bucket_at >= %s - INTERVAL '6 hours'
                    GROUP BY
                        connected_realm_id,
                        item_id,
                        CASE
                            WHEN starts_with(variant_key, 'm42:') OR starts_with(variant_key, 'm9:')
                            THEN 'base'
                            ELSE variant_key
                        END
                ) c
                GROUP BY c.item_id, c.norm_vkey
                HAVING COUNT(DISTINCT c.connected_realm_id) >= 3
                ON CONFLICT (bucket_at, item_id, variant_key) DO UPDATE SET
                    realm_count = EXCLUDED.realm_count,
                    total_listings = EXCLUDED.total_listings,
                    eu_min_copper = EXCLUDED.eu_min_copper,
                    p10_realm_min_copper = EXCLUDED.p10_realm_min_copper,
                    p25_realm_min_copper = EXCLUDED.p25_realm_min_copper,
                    p50_realm_min_copper = EXCLUDED.p50_realm_min_copper,
                    p75_realm_min_copper = EXCLUDED.p75_realm_min_copper,
                    p90_realm_min_copper = EXCLUDED.p90_realm_min_copper,
                    cheapest_realm_id = EXCLUDED.cheapest_realm_id,
                    t3_disappeared_count = EXCLUDED.t3_disappeared_count,
                    cancel_repost_count = EXCLUDED.cancel_repost_count
                """,
                (bucket_at, bucket_at),
            )
            return int(cur.rowcount or 0)

    async def list_missing_item_ids(self, *, limit: int = 100) -> list[int]:
        """Prioritize active items: T1 proven sales -> recipes -> vanished -> newest commodities."""
        async with self._pools.ingestor_conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    WITH observed AS (
                        SELECT item_id, 1 AS prio, SUM(trade_count)::BIGINT AS weight
                        FROM wow_ah.commodity_proven_sales
                        GROUP BY item_id
                        UNION ALL
                        SELECT item_id, 2 AS prio, 1::BIGINT AS weight
                        FROM wow_ah.recipe_reagents
                        UNION ALL
                        SELECT crafted_item_id AS item_id, 2 AS prio, 1::BIGINT AS weight
                        FROM wow_ah.recipes
                        WHERE crafted_item_id IS NOT NULL
                        UNION ALL
                        SELECT item_id, 3 AS prio, SUM(disappeared_count)::BIGINT AS weight
                        FROM wow_ah.realm_disappearances
                        GROUP BY item_id
                        UNION ALL
                        SELECT item_id, 4 AS prio, item_id::BIGINT AS weight
                        FROM wow_ah.commodity_latest
                        UNION ALL
                        SELECT item_id, 5 AS prio, COUNT(DISTINCT connected_realm_id)::BIGINT
                        FROM wow_ah.realm_item_current
                        GROUP BY item_id
                        HAVING COUNT(DISTINCT connected_realm_id) >= 3
                    )
                    SELECT o.item_id
                    FROM observed o
                    LEFT JOIN wow_ah.items i ON i.item_id = o.item_id
                    WHERE i.item_id IS NULL
                    GROUP BY o.item_id
                    ORDER BY MIN(o.prio) ASC, MAX(o.weight) DESC, o.item_id DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
            ).fetchall()
            return [int(r["item_id"]) for r in rows]

    async def count_missing_item_ids(self) -> int:
        async with self._pools.ingestor_conn() as conn:
            row = await (
                await conn.execute(
                    """
                    WITH observed AS (
                        SELECT item_id FROM wow_ah.commodity_latest
                        UNION
                        SELECT item_id FROM wow_ah.recipe_reagents
                        UNION
                        SELECT crafted_item_id FROM wow_ah.recipes
                        WHERE crafted_item_id IS NOT NULL
                        UNION
                        SELECT item_id FROM wow_ah.realm_disappearances
                        UNION
                        SELECT item_id FROM wow_ah.realm_item_current
                        GROUP BY item_id HAVING COUNT(DISTINCT connected_realm_id) >= 3
                    )
                    SELECT COUNT(*)::INTEGER AS cnt
                    FROM observed o
                    LEFT JOIN wow_ah.items i ON i.item_id = o.item_id
                    WHERE i.item_id IS NULL
                    """
                )
            ).fetchone()
            return int(row["cnt"]) if row else 0

    async def prune_old_history(
        self, *, hourly_days: int, proven_sales_days: int
    ) -> dict[str, Any]:
        """Prune expired history using TimescaleDB drop_chunks() when active, else DELETE."""
        now = datetime.now(UTC)
        hourly_cutoff = now - timedelta(days=max(7, hourly_days))
        sales_cutoff = now - timedelta(days=max(7, proven_sales_days))
        async with self._pools.ingestor_conn() as conn, conn.transaction():
            ts_ext = await (
                await conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).fetchone()
            if ts_ext:
                c1 = await (
                    await conn.execute(
                        "SELECT drop_chunks('wow_ah.commodity_hourly_stats', older_than => %s)",
                        (hourly_cutoff,),
                    )
                ).fetchall()
                c2 = await (
                    await conn.execute(
                        "SELECT drop_chunks('wow_ah.commodity_proven_sales', older_than => %s)",
                        (sales_cutoff,),
                    )
                ).fetchall()
                c3 = await (
                    await conn.execute(
                        "SELECT drop_chunks('wow_ah.realm_item_eu_hourly', older_than => %s)",
                        (hourly_cutoff,),
                    )
                ).fetchall()
                c4 = await (
                    await conn.execute(
                        "SELECT drop_chunks('wow_ah.realm_disappearances', older_than => %s)",
                        (sales_cutoff,),
                    )
                ).fetchall()
                return {
                    "mode": "timescaledb_drop_chunks",
                    "commodity_hourly_chunks_dropped": len(c1),
                    "proven_sales_chunks_dropped": len(c2),
                    "realm_eu_hourly_chunks_dropped": len(c3),
                    "realm_disappearances_chunks_dropped": len(c4),
                }

            d1 = await conn.execute(
                "DELETE FROM wow_ah.commodity_hourly_stats WHERE bucket_at < %s",
                (hourly_cutoff,),
            )
            d2 = await conn.execute(
                "DELETE FROM wow_ah.commodity_proven_sales WHERE bucket_at < %s",
                (sales_cutoff,),
            )
            d3 = await conn.execute(
                "DELETE FROM wow_ah.realm_item_eu_hourly WHERE bucket_at < %s",
                (hourly_cutoff,),
            )
            d4 = await conn.execute(
                "DELETE FROM wow_ah.realm_disappearances WHERE bucket_at < %s",
                (sales_cutoff,),
            )
            return {
                "mode": "postgres_delete",
                "commodity_hourly_deleted": int(d1.rowcount or 0),
                "proven_sales_deleted": int(d2.rowcount or 0),
                "realm_eu_hourly_deleted": int(d3.rowcount or 0),
                "realm_disappearances_deleted": int(d4.rowcount or 0),
            }


class MarketReadRepository:
    """Strictly read-only analytical repository (usable by both Agent pool and Ingress UI)."""

    def __init__(self, conn_factory: ConnFactory) -> None:
        self._conn_factory = conn_factory

    def _conn(self) -> AbstractAsyncContextManager[AsyncConnection[DictRow]]:
        return self._conn_factory()

    async def get_market_overview(self) -> dict[str, Any]:
        async with self._conn() as conn:
            comm_cursor = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.snapshot_cursors WHERE scope_key = 'commodities'"
                )
            ).fetchone()
            realm_stats = await (
                await conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_realms,
                        COUNT(*) FILTER (WHERE last_status = 'ok') AS realms_ok,
                        COUNT(*) FILTER (WHERE last_status = 'error') AS realms_error,
                        MAX(last_ingested_at) AS last_realm_sync,
                        COALESCE(SUM(auctions_seen), 0)::BIGINT AS total_realm_auctions
                    FROM wow_ah.snapshot_cursors
                    WHERE scope_key LIKE 'realm:%'
                    """
                )
            ).fetchone()
            counts = await (
                await conn.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM wow_ah.items) AS known_items,
                        (SELECT COUNT(*) FROM wow_ah.commodity_latest) AS tracked_commodities,
                        (SELECT COUNT(*) FROM wow_ah.connected_realms) AS known_connected_realms,
                        (SELECT COUNT(*) FROM wow_ah.recipes) AS tracked_recipes,
                        (SELECT COUNT(*) FROM wow_ah.shuffle_rules
                         WHERE enabled) AS enabled_shuffles,
                        (SELECT COALESCE(SUM(trade_count), 0)::BIGINT
                         FROM wow_ah.commodity_proven_sales
                         WHERE bucket_at >= now() - INTERVAL '24 hours') AS proven_trades_24h,
                        (SELECT COALESCE(SUM(units_sold), 0)::BIGINT
                         FROM wow_ah.commodity_proven_sales
                         WHERE bucket_at >= now() - INTERVAL '24 hours') AS proven_units_24h,
                        (SELECT COALESCE(SUM(trade_count), 0)::BIGINT
                         FROM wow_ah.commodity_proven_sales
                         WHERE bucket_at >= now() - INTERVAL '14 days') AS proven_trades_14d
                    """
                )
            ).fetchone()
            ts_info: dict[str, Any] = {
                "enabled": False,
                "hypertables": 0,
                "total_chunks": 0,
                "compressed_chunks": 0,
                "continuous_aggregate_active": False,
            }
            ts_row = await (
                await conn.execute(
                    "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'"
                )
            ).fetchone()
            if ts_row:
                ts_info["enabled"] = True
                ts_info["version"] = str(ts_row["extversion"])
                try:
                    ht_row = await (
                        await conn.execute(
                            """
                            SELECT COUNT(*)::INTEGER AS cnt
                            FROM timescaledb_information.hypertables
                            WHERE hypertable_schema = 'wow_ah'
                            """
                        )
                    ).fetchone()
                    ch_row = await (
                        await conn.execute(
                            """
                            SELECT
                                COUNT(*)::INTEGER AS total_chunks,
                                COUNT(*) FILTER (WHERE is_compressed)::INTEGER AS compressed_chunks
                            FROM timescaledb_information.chunks
                            WHERE hypertable_schema = 'wow_ah'
                            """
                        )
                    ).fetchone()
                    ca_row = await (
                        await conn.execute(
                            """
                            SELECT 1
                            FROM timescaledb_information.continuous_aggregates
                            WHERE view_schema = 'wow_ah'
                              AND view_name = 'cagg_commodity_daily_evidence'
                            """
                        )
                    ).fetchone()
                    ts_info["hypertables"] = int(ht_row["cnt"]) if ht_row else 0
                    ts_info["total_chunks"] = int(ch_row["total_chunks"]) if ch_row else 0
                    ts_info["compressed_chunks"] = int(ch_row["compressed_chunks"]) if ch_row else 0
                    ts_info["continuous_aggregate_active"] = ca_row is not None
                except Exception as exc:
                    logger.debug("Skipping optional TimescaleDB metadata introspection: %s", exc)

            return {
                "commodities_cursor": dict(comm_cursor) if comm_cursor else None,
                "realms_sync": dict(realm_stats) if realm_stats else {},
                "counts": dict(counts) if counts else {},
                "timescaledb": ts_info,
            }

    async def list_connected_realms(self) -> list[dict[str, Any]]:
        async with self._conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT r.*, c.last_ingested_at, c.last_status, c.auctions_seen
                    FROM wow_ah.connected_realms r
                    LEFT JOIN wow_ah.snapshot_cursors c
                        ON c.scope_key = 'realm:' || r.connected_realm_id::text
                    ORDER BY r.primary_name ASC
                    """
                )
            ).fetchall()
            return [dict(r) for r in rows]

    async def search_items(
        self, query: str = "", *, commodities_only: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        q = query.strip().lower()
        async with self._conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT
                        i.item_id,
                        CASE
                            WHEN i.craft_tier IS NOT NULL
                                 AND i.name NOT LIKE '%%Tier%%'
                                 AND i.name NOT LIKE '%%[T%%'
                            THEN i.name || ' [T' || i.craft_tier::text || ']'
                            ELSE i.name
                        END AS name,
                        i.quality, i.item_class, i.item_subclass,
                        i.sell_price_copper, i.craft_tier, i.is_commodity,
                        cl.min_copper AS latest_min_copper,
                        cl.p50_copper AS latest_p50_copper,
                        cl.total_qty AS latest_qty,
                        ps.t1_trade_count_14d,
                        ps.t1_units_sold_14d,
                        ps.t1_p50_copper_14d
                    FROM wow_ah.items i
                    LEFT JOIN wow_ah.commodity_latest cl ON cl.item_id = i.item_id
                    LEFT JOIN wow_ah.v_commodity_14d_proven_summary ps ON ps.item_id = i.item_id
                    WHERE (%s = '' OR lower(i.name) LIKE '%%' || %s || '%%' OR i.item_id::text = %s)
                      AND (NOT %s OR cl.item_id IS NOT NULL)
                    ORDER BY COALESCE(ps.t1_trade_count_14d, 0) DESC, i.name ASC
                    LIMIT %s
                    """,
                    (q, q, q, commodities_only, limit),
                )
            ).fetchall()
            return [dict(r) for r in rows]

    async def list_shuffle_rules(self) -> list[dict[str, Any]]:
        async with self._conn() as conn:
            rows = await (
                await conn.execute("SELECT * FROM wow_ah.shuffle_rules ORDER BY slug ASC")
            ).fetchall()
            return [dict(r) for r in rows]

    async def get_item_statistics(self, item_id: int, *, days: int = 14) -> dict[str, Any]:
        cutoff = datetime.now(UTC) - timedelta(days=max(1, min(90, days)))
        async with self._conn() as conn:
            item_row = await (
                await conn.execute("SELECT * FROM wow_ah.items WHERE item_id = %s", (item_id,))
            ).fetchone()
            latest_comm = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.commodity_latest WHERE item_id = %s", (item_id,)
                )
            ).fetchone()
            proven_rows = await (
                await conn.execute(
                    """
                    SELECT bucket_at, unit_price_copper, trade_count, units_sold
                    FROM wow_ah.commodity_proven_sales
                    WHERE item_id = %s AND bucket_at >= %s
                    ORDER BY bucket_at ASC
                    """,
                    (item_id, cutoff),
                )
            ).fetchall()
            hourly_rows = await (
                await conn.execute(
                    """
                    SELECT
                        bucket_at, listing_count, total_qty,
                        min_copper, p10_copper, p25_copper, p50_copper, p75_copper, p90_copper,
                        depth_5pct_qty, depth_10pct_qty,
                        cost_buy_10_copper, cost_buy_100_copper, cost_buy_1000_copper,
                        hhi_concentration,
                        t1_sales_count, t1_units_sold, t1_min_copper, t1_p50_copper, t1_max_copper,
                        t2_clearing_count, t2_units_cleared, t2_p50_copper,
                        t3_disappeared_count, t3_disappeared_units,
                        cancel_repost_count, t4_short_expired_count
                    FROM wow_ah.commodity_hourly_stats
                    WHERE item_id = %s AND bucket_at >= %s
                    ORDER BY bucket_at ASC
                    """,
                    (item_id, cutoff),
                )
            ).fetchall()
            realm_listings = await (
                await conn.execute(
                    """
                    SELECT c.*, r.primary_name AS realm_name
                    FROM wow_ah.realm_item_current c
                    LEFT JOIN wow_ah.connected_realms r
                        ON r.connected_realm_id = c.connected_realm_id
                    WHERE c.item_id = %s
                    ORDER BY c.min_buyout_copper ASC
                    LIMIT 120
                    """,
                    (item_id,),
                )
            ).fetchall()

        proven_list = [dict(r) for r in proven_rows]
        hourly_list = [dict(r) for r in hourly_rows]
        realm_list = [dict(r) for r in realm_listings]

        t1_pairs = [(int(r["unit_price_copper"]), int(r["trade_count"])) for r in proven_list]
        t1_units = sum(int(r["units_sold"]) for r in proven_list)
        t1_dist = compute_price_distribution(t1_pairs, total_qty=t1_units, min_samples_warning=10)

        daily_units: dict[str, int] = defaultdict(int)
        for r in proven_list:
            daily_units[r["bucket_at"].strftime("%Y-%m-%d")] += int(r["units_sold"])
        vol_p25, vol_p50, vol_p75 = scalar_quantiles(list(daily_units.values()))

        # Evidence totals across the window
        evidence_totals = {
            "t1_proven_trades": sum(int(h["t1_sales_count"]) for h in hourly_list),
            "t1_proven_units": sum(int(h["t1_units_sold"]) for h in hourly_list),
            "t2_clearing_count": sum(int(h["t2_clearing_count"]) for h in hourly_list),
            "t2_clearing_units": sum(int(h["t2_units_cleared"]) for h in hourly_list),
            "t3_disappeared_count": sum(int(h["t3_disappeared_count"]) for h in hourly_list),
            "t3_disappeared_units": sum(int(h["t3_disappeared_units"]) for h in hourly_list),
            "cancel_repost_count": sum(int(h["cancel_repost_count"]) for h in hourly_list),
            "t4_short_expired_count": sum(int(h["t4_short_expired_count"]) for h in hourly_list),
        }

        realm_dist = (
            compute_price_distribution(
                [(int(r["min_buyout_copper"]), 1) for r in realm_list],
                total_qty=sum(int(r["total_qty"]) for r in realm_list),
                min_samples_warning=15,
            ).to_summary_dict()
            if realm_list
            else None
        )

        item_dict = dict(item_row) if item_row else {"item_id": item_id, "name": f"Item #{item_id}"}
        if (
            item_dict.get("craft_tier")
            and "Tier" not in str(item_dict.get("name") or "")
            and "[T" not in str(item_dict.get("name") or "")
        ):
            item_dict["name"] = f"{item_dict['name']} [T{item_dict['craft_tier']}]"

        return {
            "item": item_dict,
            "window_days": days,
            "latest_commodity": dict(latest_comm) if latest_comm else None,
            "proven_t1_distribution": t1_dist.to_summary_dict(),
            "daily_proven_volume": {"p25": vol_p25, "p50": vol_p50, "p75": vol_p75},
            "evidence_breakdown": evidence_totals,
            "weekday_seasonality": compute_weekday_seasonality(proven_list),
            "hourly_history": hourly_list[-168:],  # last 7 days of hourly buckets for charts
            "eu_realm_distribution": realm_dist,
            "eu_realm_listings": realm_list,
        }

    async def _load_proven_sales_window(self, days: int = 14) -> dict[int, list[dict[str, Any]]]:
        cutoff = datetime.now(UTC) - timedelta(days=max(1, min(60, days)))
        async with self._conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT bucket_at, item_id, unit_price_copper, trade_count, units_sold
                    FROM wow_ah.commodity_proven_sales
                    WHERE bucket_at >= %s
                    """,
                    (cutoff,),
                )
            ).fetchall()
        grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            grouped[int(r["item_id"])].append(dict(r))
        return grouped

    async def _load_items_map(self) -> dict[int, dict[str, Any]]:
        async with self._conn() as conn:
            rows = await (await conn.execute("SELECT * FROM wow_ah.items")).fetchall()
        result: dict[int, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            if (
                d.get("craft_tier")
                and "Tier" not in str(d.get("name") or "")
                and "[T" not in str(d.get("name") or "")
            ):
                d["name"] = f"{d['name']} [T{d['craft_tier']}]"
            result[int(d["item_id"])] = d
        return result

    async def _load_realms_map(self) -> dict[int, dict[str, Any]]:
        async with self._conn() as conn:
            rows = await (await conn.execute("SELECT * FROM wow_ah.connected_realms")).fetchall()
        return {int(r["connected_realm_id"]): dict(r) for r in rows}

    async def _load_commodity_latest_with_names(self) -> list[dict[str, Any]]:
        async with self._conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT
                        cl.*,
                        CASE
                            WHEN i.name IS NULL THEN 'Item #' || cl.item_id::text
                            WHEN i.craft_tier IS NOT NULL
                                 AND i.name NOT LIKE '%%Tier%%'
                                 AND i.name NOT LIKE '%%[T%%'
                            THEN i.name || ' [T' || i.craft_tier::text || ']'
                            ELSE i.name
                        END AS item_name
                    FROM wow_ah.commodity_latest cl
                    LEFT JOIN wow_ah.items i ON i.item_id = cl.item_id
                    """
                )
            ).fetchall()
        return [dict(r) for r in rows]

    async def find_commodity_cycle_opportunities(
        self,
        *,
        days: int = 14,
        min_proven_trades: int = 12,
        min_median_roi_pct: float = 8.0,
        min_batch_profit_gold: int = 50,
        limit: int = 40,
    ) -> list[Opportunity]:
        latest = await self._load_commodity_latest_with_names()
        proven = await self._load_proven_sales_window(days=days)
        return analyze_commodity_cycles(
            latest_rows=latest,
            proven_sales_by_item=proven,
            min_proven_trades=min_proven_trades,
            min_median_roi_pct=min_median_roi_pct,
            min_batch_profit_copper=min_batch_profit_gold * 10_000,
            limit=limit,
        )

    async def find_crafting_opportunities(
        self,
        *,
        days: int = 14,
        resourcefulness_pct: float = 0.0,
        multicraft_pct: float = 0.0,
        default_concentration_cost: int = 150,
        batch_crafts: int = 10,
        min_proven_trades: int = 4,
        limit: int = 40,
    ) -> dict[str, list[Opportunity]]:
        async with self._conn() as conn:
            recipe_rows = await (await conn.execute("SELECT * FROM wow_ah.recipes")).fetchall()
            reagent_rows = await (
                await conn.execute("SELECT * FROM wow_ah.recipe_reagents")
            ).fetchall()
        latest_list = await self._load_commodity_latest_with_names()
        latest_by_item = {int(r["item_id"]): r for r in latest_list}
        proven = await self._load_proven_sales_window(days=days)
        items_map = await self._load_items_map()

        reagents_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in reagent_rows:
            reagents_by_recipe[int(r["recipe_id"])].append(dict(r))

        craft, conc = analyze_crafting_and_concentration(
            recipes=[dict(r) for r in recipe_rows],
            reagents_by_recipe=reagents_by_recipe,
            latest_by_item=latest_by_item,
            proven_sales_by_item=proven,
            items_by_id=items_map,
            resourcefulness_pct=resourcefulness_pct,
            multicraft_pct=multicraft_pct,
            default_concentration_cost=default_concentration_cost,
            batch_crafts=batch_crafts,
            min_proven_trades=min_proven_trades,
            limit=limit,
        )
        return {"crafting": craft, "concentration": conc}

    async def get_profession_tree_rankings(
        self,
        *,
        days: int = 14,
        default_concentration_cost: int = 150,
        min_high_tier_trades: int = 2,
    ) -> dict[str, Any]:
        cutoff = datetime.now(UTC) - timedelta(days=max(1, min(60, days)))
        async with self._conn() as conn:
            recipe_rows = await (await conn.execute("SELECT * FROM wow_ah.recipes")).fetchall()
            hrs_row = await (
                await conn.execute(
                    "SELECT COUNT(DISTINCT bucket_at)::INTEGER AS hrs "
                    "FROM wow_ah.commodity_hourly_stats WHERE bucket_at >= %s",
                    (cutoff,),
                )
            ).fetchone()
        observed_hours = max(1, int(hrs_row["hrs"])) if hrs_row and hrs_row["hrs"] else 1
        latest_list = await self._load_commodity_latest_with_names()
        latest_by_item = {int(r["item_id"]): r for r in latest_list}
        proven = await self._load_proven_sales_window(days=days)
        items_map = await self._load_items_map()
        return rank_profession_trees(
            recipes=[dict(r) for r in recipe_rows],
            latest_by_item=latest_by_item,
            proven_sales_by_item=proven,
            items_by_id=items_map,
            observed_hours=observed_hours,
            default_concentration_cost=default_concentration_cost,
            min_high_tier_trades=min_high_tier_trades,
        )

    async def find_arbitrage_opportunities(
        self,
        *,
        days: int = 14,
        min_realms: int = 10,
        min_vanished_sales: int = 5,
        min_vanished_realms: int = 3,
        min_median_profit_gold: int = 1500,
        min_roi_pct: float = 20.0,
        max_sell_days: int = 21,
        include_ru_realms: bool = False,
        limit: int = 40,
    ) -> list[Opportunity]:
        cutoff_current = datetime.now(UTC) - timedelta(hours=12)
        cutoff_dis = datetime.now(UTC) - timedelta(days=max(1, min(60, days)))
        async with self._conn() as conn:
            dis_rows = await (
                await conn.execute(
                    """
                    SELECT bucket_at, connected_realm_id, item_id, variant_key,
                           buyout_copper, disappeared_count, listed_hours_p50, tracked_from_post
                    FROM wow_ah.realm_disappearances
                    WHERE bucket_at >= %s
                    """,
                    (cutoff_dis,),
                )
            ).fetchall()
            if not dis_rows:
                return []
            candidate_item_ids = sorted({int(r["item_id"]) for r in dis_rows})
            rows = await (
                await conn.execute(
                    """
                    SELECT *
                    FROM wow_ah.realm_item_current
                    WHERE bucket_at >= %s AND item_id = ANY(%s)
                    """,
                    (cutoff_current, candidate_item_ids),
                )
            ).fetchall()
            hourly_rows = await (
                await conn.execute(
                    """
                    SELECT
                        item_id,
                        variant_key,
                        COUNT(DISTINCT bucket_at)::INTEGER AS observed_hours_14d,
                        SUM(t3_disappeared_count)::INTEGER AS hourly_t3_14d,
                        SUM(cancel_repost_count)::INTEGER AS cancel_reposts_14d,
                        AVG(total_listings)::DOUBLE PRECISION AS avg_active_listings
                    FROM wow_ah.realm_item_eu_hourly
                    WHERE bucket_at >= %s AND item_id = ANY(%s)
                    GROUP BY item_id, variant_key
                    """,
                    (cutoff_dis, candidate_item_ids),
                )
            ).fetchall()
            char_realm_rows = await (
                await conn.execute("SELECT DISTINCT realm FROM wow_ah.characters")
            ).fetchall()
        dis_by_key: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
        for r in dis_rows:
            dis_by_key[(int(r["item_id"]), str(r["variant_key"]))].append(dict(r))

        hourly_by_key: dict[tuple[int, str], dict[str, Any]] = {
            (int(r["item_id"]), str(r["variant_key"])): dict(r) for r in hourly_rows
        }

        realms_map = await self._load_realms_map()
        items_map = await self._load_items_map()
        char_realms_norm = {
            str(r["realm"]).replace(" ", "").replace("'", "").replace("-", "").lower()
            for r in char_realm_rows
            if r.get("realm")
        }
        owned_realm_ids: set[int] = set()
        if char_realms_norm:
            for rid, rmeta in realms_map.items():
                candidates = [str(rmeta.get("primary_name") or "")] + [
                    str(n) for n in (rmeta.get("realm_names") or [])
                ]
                for cname in candidates:
                    cnorm = cname.replace(" ", "").replace("'", "").replace("-", "").lower()
                    if cnorm in char_realms_norm:
                        owned_realm_ids.add(rid)
                        break

        return analyze_cross_realm_arbitrage(
            realm_current_rows=[dict(r) for r in rows],
            disappearances_by_key=dis_by_key,
            hourly_totals_by_key=hourly_by_key,
            realms_by_id=realms_map,
            items_by_id=items_map,
            min_realms=min_realms,
            min_vanished_sales=min_vanished_sales,
            min_vanished_realms=min_vanished_realms,
            min_batch_profit_copper=min_median_profit_gold * 10_000,
            min_weekly_profit_copper=min(min_median_profit_gold, 1000) * 10_000,
            max_sell_days=float(max_sell_days),
            min_roi_pct=min_roi_pct,
            excluded_locales=() if include_ru_realms else ("ruru",),
            owned_realm_ids=owned_realm_ids,
            limit=limit,
        )

    async def list_probable_realm_sales(
        self,
        *,
        min_vanished: int = 3,
        max_cancel_ratio: float = 0.35,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """List non-commodity items with clean probable sales & expected list time before sale."""
        async with self._conn() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT *
                    FROM wow_ah.v_probable_realm_sales
                    WHERE vanished_14d >= %s
                      AND vanished_realms_14d >= 2
                      AND cancel_ratio_14d <= %s
                    ORDER BY vanished_14d DESC, vanished_realms_14d DESC
                    LIMIT %s
                    """,
                    (min_vanished, max_cancel_ratio, limit),
                )
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            obs_days = max(1.0 / 24.0, float(d.get("observed_hours_14d") or 1) / 24.0)
            daily_sales = float(d["vanished_14d"]) / obs_days
            avg_active = float(d.get("avg_active_listings") or 0.0)
            d["est_daily_eu_sales"] = round(daily_sales, 2)
            d["expected_days_to_sell"] = (
                round(avg_active / daily_sales, 1) if daily_sales > 0 and avg_active > 0 else None
            )
            out.append(d)
        return out

    async def find_hard_floor_opportunities(self, *, limit: int = 40) -> list[Opportunity]:
        cutoff = datetime.now(UTC) - timedelta(hours=12)
        cutoff_14d = datetime.now(UTC) - timedelta(days=14)
        async with self._conn() as conn:
            realm_rows = await (
                await conn.execute(
                    """
                    SELECT c.*
                    FROM wow_ah.realm_item_current c
                    JOIN wow_ah.items i ON i.item_id = c.item_id
                    WHERE c.bucket_at >= %s
                      AND i.sell_price_copper > 0
                      AND c.min_buyout_copper < i.sell_price_copper
                    """,
                    (cutoff,),
                )
            ).fetchall()
            shuffle_rows = await (
                await conn.execute("SELECT * FROM wow_ah.shuffle_rules WHERE enabled")
            ).fetchall()
            deck_ps_rows = await (
                await conn.execute(
                    """
                    SELECT *
                    FROM wow_ah.v_probable_realm_sales
                    WHERE item_name LIKE 'Darkmoon Deck: %%'
                    """
                )
            ).fetchall()
            deck_ids = sorted({int(r["item_id"]) for r in deck_ps_rows})
            deck_realm_rows: list[dict[str, Any]] = []
            if deck_ids:
                deck_realm_rows = [
                    dict(r)
                    for r in await (
                        await conn.execute(
                            """
                            SELECT connected_realm_id, item_id, min_buyout_copper
                            FROM wow_ah.realm_item_current
                            WHERE bucket_at >= %s AND item_id = ANY(%s)
                            """,
                            (cutoff, deck_ids),
                        )
                    ).fetchall()
                ]
            hrs_row = await (
                await conn.execute(
                    "SELECT COUNT(DISTINCT bucket_at)::INTEGER AS hrs "
                    "FROM wow_ah.commodity_hourly_stats WHERE bucket_at >= %s",
                    (cutoff_14d,),
                )
            ).fetchone()

        deck_ps_map = {int(r["item_id"]): dict(r) for r in deck_ps_rows}
        deck_realms_by_item: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for dr in deck_realm_rows:
            deck_realms_by_item[int(dr["item_id"])].append(dr)
        observed_hours = max(1, int(hrs_row["hrs"])) if hrs_row and hrs_row["hrs"] else 1

        comm_latest = await self._load_commodity_latest_with_names()
        items_map = await self._load_items_map()
        realms_map = await self._load_realms_map()
        proven = await self._load_proven_sales_window(days=14)
        return analyze_hard_floors(
            commodity_latest=comm_latest,
            realm_current_rows=[dict(r) for r in realm_rows],
            items_by_id=items_map,
            realms_by_id=realms_map,
            shuffle_rules=[dict(r) for r in shuffle_rows],
            proven_sales_by_item=proven,
            deck_probable_sales=deck_ps_map,
            deck_realm_rows_by_item=deck_realms_by_item,
            observed_hours=observed_hours,
            limit=limit,
        )

    async def get_dashboard_opportunities(self, *, per_strategy: int = 8) -> dict[str, Any]:
        cycles = await self.find_commodity_cycle_opportunities(limit=per_strategy)
        craft_res = await self.find_crafting_opportunities(limit=per_strategy)
        arb = await self.find_arbitrage_opportunities(limit=per_strategy)
        floors = await self.find_hard_floor_opportunities(limit=per_strategy)
        return {
            "hard_floors": floors,
            "concentration": craft_res["concentration"],
            "commodity_cycles": cycles,
            "crafting": craft_res["crafting"],
            "arbitrage": arb,
        }

    async def list_characters(self) -> list[dict[str, Any]]:
        async with self._conn() as conn:
            chars = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.characters ORDER BY last_import_at DESC, name ASC"
                )
            ).fetchall()
            profs = await (
                await conn.execute(
                    "SELECT * FROM wow_ah.character_professions "
                    "ORDER BY character_key, profession_name"
                )
            ).fetchall()
        profs_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in profs:
            profs_by_c[str(p["character_key"])].append(dict(p))
        return [
            {**dict(c), "professions": profs_by_c.get(str(c["character_key"]), [])} for c in chars
        ]

    async def get_character_action_plans(
        self, *, days: int = 14, min_proven_trades: int = 5
    ) -> dict[str, Any]:
        async with self._conn() as conn:
            chars = [
                dict(r)
                for r in await (
                    await conn.execute("SELECT * FROM wow_ah.characters ORDER BY name ASC")
                ).fetchall()
            ]
            profs = [
                dict(r)
                for r in await (
                    await conn.execute("SELECT * FROM wow_ah.character_professions")
                ).fetchall()
            ]
            char_recs = [
                dict(r)
                for r in await (
                    await conn.execute("SELECT * FROM wow_ah.character_recipes WHERE learned")
                ).fetchall()
            ]
            all_recipes = [
                dict(r)
                for r in await (await conn.execute("SELECT * FROM wow_ah.recipes")).fetchall()
            ]
            reagent_rows = await (
                await conn.execute("SELECT * FROM wow_ah.recipe_reagents")
            ).fetchall()

        reagents_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in reagent_rows:
            reagents_by_recipe[int(r["recipe_id"])].append(dict(r))

        latest_list = await self._load_commodity_latest_with_names()
        latest_by_item = {int(r["item_id"]): r for r in latest_list}
        proven = await self._load_proven_sales_window(days=days)
        items_map = await self._load_items_map()

        return build_character_action_plans(
            characters=chars,
            professions=profs,
            char_recipes=char_recs,
            all_recipes=all_recipes,
            reagents_by_recipe=reagents_by_recipe,
            latest_by_item=latest_by_item,
            proven_sales_by_item=proven,
            items_by_id=items_map,
            min_proven_trades=min_proven_trades,
        )

    async def get_knowledge_investment_advice(
        self, *, days: int = 14, min_proven_trades: int = 5
    ) -> list[dict[str, Any]]:
        async with self._conn() as conn:
            profs = [
                dict(r)
                for r in await (
                    await conn.execute(
                        "SELECT * FROM wow_ah.character_professions "
                        "ORDER BY character_key, profession_name"
                    )
                ).fetchall()
            ]
            nodes = [
                dict(r)
                for r in await (
                    await conn.execute("SELECT * FROM wow_ah.character_spec_nodes")
                ).fetchall()
            ]
            all_recipes = [
                dict(r)
                for r in await (await conn.execute("SELECT * FROM wow_ah.recipes")).fetchall()
            ]
            reagent_rows = await (
                await conn.execute("SELECT * FROM wow_ah.recipe_reagents")
            ).fetchall()

        reagents_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in reagent_rows:
            reagents_by_recipe[int(r["recipe_id"])].append(dict(r))

        latest_list = await self._load_commodity_latest_with_names()
        latest_by_item = {int(r["item_id"]): r for r in latest_list}
        proven = await self._load_proven_sales_window(days=days)
        items_map = await self._load_items_map()

        return build_knowledge_investment_advice(
            professions=profs,
            spec_nodes=nodes,
            all_recipes=all_recipes,
            reagents_by_recipe=reagents_by_recipe,
            latest_by_item=latest_by_item,
            proven_sales_by_item=proven,
            items_by_id=items_map,
            min_proven_trades=min_proven_trades,
        )

    async def get_next_actions(
        self, *, days: int = 14, include_ru_realms: bool = False
    ) -> dict[str, Any]:
        cutoff = datetime.now(UTC) - timedelta(days=max(1, min(60, days)))
        cutoff_current = datetime.now(UTC) - timedelta(hours=12)
        async with self._conn() as conn:
            recipe_rows = [
                dict(r)
                for r in await (await conn.execute("SELECT * FROM wow_ah.recipes")).fetchall()
            ]
            hrs_row = await (
                await conn.execute(
                    "SELECT COUNT(DISTINCT bucket_at)::INTEGER AS hrs "
                    "FROM wow_ah.commodity_hourly_stats WHERE bucket_at >= %s",
                    (cutoff,),
                )
            ).fetchone()
            char_cnt_row = await (
                await conn.execute("SELECT COUNT(*)::INTEGER AS c FROM wow_ah.characters")
            ).fetchone()
            learned_rows = await (
                await conn.execute(
                    "SELECT DISTINCT recipe_id FROM wow_ah.character_recipes WHERE learned"
                )
            ).fetchall()
            char_prof_rows = [
                dict(r)
                for r in await (
                    await conn.execute(
                        "SELECT character_key, profession_name, skill_level, max_skill_level "
                        "FROM wow_ah.character_professions"
                    )
                ).fetchall()
            ]

            scroll_ids = sorted(
                {
                    int(r["recipe_scroll_item_id"])
                    for r in recipe_rows
                    if r.get("recipe_scroll_item_id")
                }
            )
            scroll_market: dict[int, dict[str, Any]] = {}
            if scroll_ids:
                sm_rows = await (
                    await conn.execute(
                        """
                        SELECT
                            c.item_id,
                            MIN(c.min_buyout_copper) AS eu_min_copper,
                            percentile_disc(0.50) WITHIN GROUP (
                                ORDER BY c.min_buyout_copper
                            ) AS eu_p50_copper,
                            COUNT(DISTINCT c.connected_realm_id)::INTEGER AS realms_listed,
                            (ARRAY_AGG(cr.primary_name ORDER BY c.min_buyout_copper ASC))[1]
                                AS cheapest_realm_name,
                            (ARRAY_AGG(cr.locale ORDER BY c.min_buyout_copper ASC))[1]
                                AS cheapest_realm_locale
                        FROM wow_ah.realm_item_current c
                        LEFT JOIN wow_ah.connected_realms cr
                            ON cr.connected_realm_id = c.connected_realm_id
                        WHERE c.item_id = ANY(%s)
                          AND c.bucket_at >= %s
                          AND (%s OR replace(lower(COALESCE(cr.locale, '')), '_', '') != 'ruru')
                        GROUP BY c.item_id
                        """,
                        (scroll_ids, cutoff_current, include_ru_realms),
                    )
                ).fetchall()
                scroll_market = {int(r["item_id"]): dict(r) for r in sm_rows}

        observed_hours = max(1, int(hrs_row["hrs"])) if hrs_row and hrs_row["hrs"] else 1
        char_count = int(char_cnt_row["c"]) if char_cnt_row else 0
        learned_ids = {int(r["recipe_id"]) for r in learned_rows}
        proven = await self._load_proven_sales_window(days=days)
        items_map = await self._load_items_map()
        latest_comm = await self._load_commodity_latest_with_names()
        tiers_by_name: dict[str, list[tuple[int, int | None]]] = defaultdict(list)
        for row in latest_comm:
            iid = int(row["item_id"])
            imeta = items_map.get(iid) or {}
            bname = str(imeta.get("base_item_name") or row.get("item_name") or "").strip().lower()
            mc = int(row.get("min_copper") or 0)
            if bname and mc > 0:
                tiers_by_name[bname].append((mc, imeta.get("craft_tier")))
        comm_by_name: dict[str, dict[str, Any]] = {}
        for bname, pairs in tiers_by_name.items():
            pairs.sort(key=lambda x: x[0])
            comm_by_name[bname] = {
                "cheapest_copper": pairs[0][0],
                "cheapest_tier": pairs[0][1],
                "other_tier_copper": pairs[-1][0] if len(pairs) > 1 else None,
            }
        dash = await self.get_dashboard_opportunities(per_strategy=3)
        top_opps = [
            *dash["concentration"],
            *dash["hard_floors"],
            *dash["arbitrage"],
            *dash["commodity_cycles"],
            *dash["crafting"],
        ]
        near_cap: list[dict[str, Any]] = []
        if char_count > 0:
            plans = await self.get_character_action_plans(days=days)
            near_cap = list(plans.get("near_cap_alerts") or [])

        return build_next_actions(
            recipes=recipe_rows,
            proven_sales_by_item=proven,
            items_by_id=items_map,
            scroll_market_by_item=scroll_market,
            learned_recipe_ids=learned_ids,
            observed_hours=observed_hours,
            character_count=char_count,
            near_cap_alerts=near_cap,
            top_opportunities=top_opps,
            character_professions=char_prof_rows,
            commodity_latest_by_name=comm_by_name,
        )
