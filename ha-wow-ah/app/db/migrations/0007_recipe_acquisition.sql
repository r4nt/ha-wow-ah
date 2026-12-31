-- Add recipe acquisition source, difficulty, and matched AH scroll item_id
-- so ha-wow-ah can report where to obtain high-value recipes, how hard they are,
-- and what their live EU AH / vendor cost is.

ALTER TABLE wow_ah.recipes
    ADD COLUMN IF NOT EXISTS source_text TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS acquisition_kind TEXT NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS acquisition_difficulty TEXT NOT NULL DEFAULT 'unknown',
    ADD COLUMN IF NOT EXISTS recipe_scroll_item_id BIGINT;

CREATE INDEX IF NOT EXISTS idx_recipes_scroll_item
    ON wow_ah.recipes (recipe_scroll_item_id)
    WHERE recipe_scroll_item_id IS NOT NULL;
