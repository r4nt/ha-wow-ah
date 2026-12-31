-- Character professions, live Concentration, Knowledge Point trees, and exact recipe schematics
-- imported from the read-only HaWowAhCompanion WoW addon.

CREATE TABLE IF NOT EXISTS wow_ah.characters (
    character_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    realm TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT 'EU',
    class_name TEXT NOT NULL DEFAULT 'UNKNOWN',
    level INTEGER NOT NULL DEFAULT 0,
    last_import_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wow_ah.character_professions (
    character_key TEXT NOT NULL REFERENCES wow_ah.characters(character_key) ON DELETE CASCADE,
    skill_line_id INTEGER NOT NULL,
    profession_name TEXT NOT NULL,
    skill_tier_name TEXT NOT NULL DEFAULT '',
    skill_level INTEGER NOT NULL DEFAULT 0,
    max_skill_level INTEGER NOT NULL DEFAULT 0,
    skill_modifier INTEGER NOT NULL DEFAULT 0,
    concentration_qty INTEGER,
    concentration_max INTEGER NOT NULL DEFAULT 1000,
    recharge_cycle_ms INTEGER NOT NULL DEFAULT 0,
    recharge_amount INTEGER NOT NULL DEFAULT 0,
    concentration_captured_at TIMESTAMPTZ,
    unspent_kp INTEGER NOT NULL DEFAULT 0,
    resourcefulness_pct DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    multicraft_pct DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    ingenuity_pct DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_key, skill_line_id)
);

CREATE TABLE IF NOT EXISTS wow_ah.character_recipes (
    character_key TEXT NOT NULL REFERENCES wow_ah.characters(character_key) ON DELETE CASCADE,
    skill_line_id INTEGER NOT NULL,
    recipe_id INTEGER NOT NULL,
    learned BOOLEAN NOT NULL DEFAULT FALSE,
    exact_conc_cost INTEGER NOT NULL DEFAULT 0,
    skill INTEGER NOT NULL DEFAULT 0,
    difficulty INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_key, skill_line_id, recipe_id)
);

CREATE INDEX IF NOT EXISTS idx_character_recipes_recipe ON wow_ah.character_recipes (recipe_id);

CREATE TABLE IF NOT EXISTS wow_ah.character_spec_nodes (
    character_key TEXT NOT NULL REFERENCES wow_ah.characters(character_key) ON DELETE CASCADE,
    skill_line_id INTEGER NOT NULL,
    tab_id INTEGER NOT NULL,
    tab_name TEXT NOT NULL DEFAULT '',
    node_id INTEGER NOT NULL,
    parent_node_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    current_rank INTEGER NOT NULL DEFAULT 0,
    max_rank INTEGER NOT NULL DEFAULT 0,
    is_unlocked BOOLEAN NOT NULL DEFAULT FALSE,
    perks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (character_key, skill_line_id, node_id)
);

CREATE TABLE IF NOT EXISTS wow_ah.recipe_slot_reagents (
    recipe_id INTEGER NOT NULL REFERENCES wow_ah.recipes(recipe_id) ON DELETE CASCADE,
    slot_index INTEGER NOT NULL,
    required BOOLEAN NOT NULL DEFAULT TRUE,
    quantity_required INTEGER NOT NULL CHECK (quantity_required > 0),
    slot_name TEXT NOT NULL DEFAULT '',
    candidate_item_ids INTEGER[] NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (recipe_id, slot_index)
);
