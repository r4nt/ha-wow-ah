-- Track Blizzard modified_crafting_slots whose reagent quantities are omitted by the static API
-- so crafting profit never hallucinates margins from partial reagent lists.

ALTER TABLE wow_ah.recipes
    ADD COLUMN IF NOT EXISTS has_unquantified_slots BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS unquantified_slot_names TEXT[] NOT NULL DEFAULT '{}';
