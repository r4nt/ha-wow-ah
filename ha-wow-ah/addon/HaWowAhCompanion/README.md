# ha-wow-ah Companion (WoW Retail Addon)

A tiny, **strictly read-only** World of Warcraft addon that captures data Blizzard's Web API does not expose:

- **Live Concentration + exact recharge rate & timestamp** (so `ha-wow-ah` calculates live Concentration even when you are offline)
- **Full Knowledge Point (KP) specialization trees** (ranks, max ranks, unspent KP, and perk descriptions)
- **Learned recipes + full exact reagent schematics** (including every `modified_crafting_slots` quantity omitted by Blizzard's static Web API!)
- **Exact crafting stats** (Skill, Resourcefulness %, Multicraft %, Ingenuity %, Concentration cost)

## Installation

1. Copy the `HaWowAhCompanion` folder into your WoW AddOns directory:
   - **Windows:** `C:\Program Files (x86)\World of Warcraft\_retail_\Interface\AddOns\HaWowAhCompanion`
   - **Linux / Steam Deck:** `<WoW Prefix>/drive_c/Program Files (x86)/World of Warcraft/_retail_/Interface/AddOns/HaWowAhCompanion`
2. Log in on each crafting alt and **open each profession window once** (it scans automatically and prints a confirmation line; run `/hawow status` to check captured alts).
3. Type `/reload` or log out so WoW writes `WTF/Account/<YOUR_ACCOUNT>/SavedVariables/HaWowAhCompanion.lua`.
4. Upload `HaWowAhCompanion.lua` on the **Characters & KP** tab of `ha-wow-ah`, or set up automatic background uploads from your gaming PC using a dedicated write-only `COMPANION_UPLOAD_TOKEN` — see [docs/gaming-pc-agent-setup.md](../../../docs/gaming-pc-agent-setup.md) for full Windows/Linux/macOS (and AI-agent) setup instructions.

## Blizzard ToS Compliance

Zero automation, zero hardware-event hooks, zero AH posting/buying without player action. Strictly read-only `C_TradeSkillUI`, `C_CurrencyInfo`, `C_ProfSpecs`, and `C_Traits` inspection.
