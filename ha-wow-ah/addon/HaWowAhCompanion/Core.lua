-- ha-wow-ah Companion (Strictly Read-Only Export Addon)
-- Captures character professions, live Concentration + exact recharge cycle,
-- full recipe schematics (including modified crafting reagent slot quantities),
-- crafting stats, and full Knowledge Point specialization trees into SavedVariables.
-- Zero automation: only reads Blizzard C_TradeSkillUI / C_CurrencyInfo / C_ProfSpecs APIs.

local ADDON_NAME = ...
local SCHEMA_VERSION = 1

HaWowAhCompanionDB = HaWowAhCompanionDB or {}

local frame = CreateFrame("Frame")
local pendingScanTimer = nil

local function SafeCall(fn, ...)
    if type(fn) ~= "function" then
        return nil
    end
    local ok, a, b, c, d = pcall(fn, ...)
    if not ok then
        return nil
    end
    return a, b, c, d
end

local function StripMarkup(text)
    if type(text) ~= "string" then
        return ""
    end
    local cleaned = text:gsub("|[Aa]:[^|]+|[aA]", "")
    cleaned = cleaned:gsub("|c%x%x%x%x%x%x%x%x", ""):gsub("|r", "")
    cleaned = cleaned:gsub("|T[^|]+|t", "")
    cleaned = cleaned:gsub("^%s+", ""):gsub("%s+$", "")
    return cleaned
end

local function GetCharacterKey()
    local name, realm = UnitFullName("player")
    if not name or name == "" then
        name = UnitName("player") or "Unknown"
    end
    if not realm or realm == "" then
        realm = GetNormalizedRealmName() or GetRealmName() or "Unknown"
    end
    return name .. "-" .. realm, name, realm
end

local function EnsureDB()
    HaWowAhCompanionDB.schema_version = SCHEMA_VERSION
    HaWowAhCompanionDB.addon_version = "0.1.0"
    HaWowAhCompanionDB.characters = HaWowAhCompanionDB.characters or {}
    -- Reserved for future manual click-through buy/sell lists exported by ha-wow-ah
    HaWowAhCompanionDB.shopping_lists = HaWowAhCompanionDB.shopping_lists or {}
end

local function CaptureConcentration(skillLineID)
    if not C_TradeSkillUI or not C_TradeSkillUI.GetConcentrationCurrencyID or not C_CurrencyInfo then
        return nil
    end
    local currencyID = SafeCall(C_TradeSkillUI.GetConcentrationCurrencyID, skillLineID)
    if not currencyID or currencyID == 0 then
        return nil
    end
    local info = SafeCall(C_CurrencyInfo.GetCurrencyInfo, currencyID)
    if not info then
        return nil
    end
    return {
        currency_id = currencyID,
        quantity = tonumber(info.quantity) or 0,
        max_quantity = tonumber(info.maxQuantity) or 1000,
        recharging_cycle_duration_ms = tonumber(info.rechargingCycleDurationMS) or 0,
        recharging_amount_per_cycle = tonumber(info.rechargingAmountPerCycle) or 0,
        captured_at = GetServerTime(),
    }
end

local function CaptureSpecNodeRecursive(configID, tabID, tabName, pathID, parentNodeID, outNodes, visited)
    if not pathID or visited[pathID] then
        return
    end
    visited[pathID] = true

    local nodeInfo = C_Traits and SafeCall(C_Traits.GetNodeInfo, configID, pathID)
    local currentRank = 0
    local maxRank = 0
    local nodeName = ""
    local nodeDesc = ""
    if nodeInfo then
        currentRank = tonumber(nodeInfo.currentRank) or tonumber(nodeInfo.activeRank) or 0
        maxRank = tonumber(nodeInfo.maxRanks) or 0
        local entryID = nil
        if nodeInfo.activeEntry and nodeInfo.activeEntry.entryID then
            entryID = nodeInfo.activeEntry.entryID
        elseif nodeInfo.entryIDs and nodeInfo.entryIDs[1] then
            entryID = nodeInfo.entryIDs[1]
        end
        if entryID and C_Traits.GetEntryInfo and C_Traits.GetDefinitionInfo then
            local entryInfo = SafeCall(C_Traits.GetEntryInfo, configID, entryID)
            if entryInfo and entryInfo.definitionID then
                local defInfo = SafeCall(C_Traits.GetDefinitionInfo, entryInfo.definitionID)
                if defInfo then
                    nodeName = StripMarkup(defInfo.overrideName or defInfo.name or "")
                    nodeDesc = StripMarkup(defInfo.overrideDescription or defInfo.description or "")
                end
            end
        end
    end

    local state = C_ProfSpecs and SafeCall(C_ProfSpecs.GetStateForPath, pathID, configID)
    local isUnlocked = (currentRank > 0) or (state ~= nil and state ~= 0)

    local perks = {}
    if C_ProfSpecs and C_ProfSpecs.GetPerksForPath then
        local perkIDs = SafeCall(C_ProfSpecs.GetPerksForPath, pathID)
        if type(perkIDs) == "table" then
            for _, perkID in ipairs(perkIDs) do
                local perkDesc = SafeCall(C_ProfSpecs.GetDescriptionForPerk, perkID)
                local unlockRank = SafeCall(C_ProfSpecs.GetUnlockRankForPerk, perkID)
                local perkState = SafeCall(C_ProfSpecs.GetStateForPerk, perkID, configID)
                table.insert(perks, {
                    perk_id = perkID,
                    unlock_rank = tonumber(unlockRank) or 0,
                    unlocked = (perkState ~= nil and perkState ~= 0),
                    description = StripMarkup(perkDesc or ""),
                })
            end
        end
    end

    if nodeName == "" and C_ProfSpecs and C_ProfSpecs.GetDescriptionForPath then
        nodeDesc = StripMarkup(SafeCall(C_ProfSpecs.GetDescriptionForPath, pathID) or "")
    end

    table.insert(outNodes, {
        tab_id = tabID,
        tab_name = tabName,
        node_id = pathID,
        parent_node_id = parentNodeID or 0,
        name = nodeName ~= "" and nodeName or ("Node #" .. tostring(pathID)),
        description = nodeDesc,
        current_rank = currentRank,
        max_rank = maxRank,
        is_unlocked = isUnlocked and true or false,
        perks = perks,
    })

    if C_ProfSpecs and C_ProfSpecs.GetChildrenForPath then
        local children = SafeCall(C_ProfSpecs.GetChildrenForPath, pathID)
        if type(children) == "table" then
            for _, childID in ipairs(children) do
                CaptureSpecNodeRecursive(configID, tabID, tabName, childID, pathID, outNodes, visited)
            end
        end
    end
end

local function CaptureKnowledgeTree(skillLineID)
    if not C_ProfSpecs or not C_ProfSpecs.GetConfigIDForSkillLine then
        return 0, {}
    end
    local configID = SafeCall(C_ProfSpecs.GetConfigIDForSkillLine, skillLineID)
    if not configID or configID == 0 then
        return 0, {}
    end

    local unspentKP = 0
    if C_ProfSpecs.GetCurrencyInfoForSkillLine then
        local currInfo = SafeCall(C_ProfSpecs.GetCurrencyInfoForSkillLine, skillLineID)
        if currInfo and currInfo.numAvailable then
            unspentKP = tonumber(currInfo.numAvailable) or 0
        end
    end

    local nodes = {}
    local visited = {}
    local tabIDs = SafeCall(C_ProfSpecs.GetSpecTabIDsForSkillLine, skillLineID)
    if type(tabIDs) == "table" then
        for _, tabID in ipairs(tabIDs) do
            local tabInfo = SafeCall(C_ProfSpecs.GetTabInfo, tabID)
            local tabName = StripMarkup(tabInfo and tabInfo.name or ("Tab #" .. tostring(tabID)))
            local rootPathID = SafeCall(C_ProfSpecs.GetRootPathForTab, tabID)
            if rootPathID then
                CaptureSpecNodeRecursive(configID, tabID, tabName, rootPathID, 0, nodes, visited)
            end
        end
    end

    return unspentKP, nodes
end

local function ExtractBonusStats(opInfo)
    local stats = {
        resourcefulness_pct = 0,
        multicraft_pct = 0,
        ingenuity_pct = 0,
        skill = 0,
        difficulty = 0,
        concentration_cost = 0,
    }
    if type(opInfo) ~= "table" then
        return stats
    end
    stats.skill = (tonumber(opInfo.baseSkill) or 0) + (tonumber(opInfo.bonusSkill) or 0)
    stats.difficulty = (tonumber(opInfo.baseDifficulty) or 0) + (tonumber(opInfo.bonusDifficulty) or 0)
    stats.concentration_cost = tonumber(opInfo.concentrationCost) or 0

    if type(opInfo.bonusStats) == "table" then
        for _, bs in ipairs(opInfo.bonusStats) do
            local label = StripMarkup(bs.bonusStatName or ""):lower()
            local pct = tonumber(bs.ratingPct) or tonumber(bs.bonusStatValue) or 0
            if label:find("resourcefulness") then
                stats.resourcefulness_pct = pct
            elseif label:find("multicraft") then
                stats.multicraft_pct = pct
            elseif label:find("ingenuity") then
                stats.ingenuity_pct = pct
            end
        end
    end
    return stats
end

local function CaptureRecipes(skillLineID)
    if not C_TradeSkillUI or not C_TradeSkillUI.GetAllRecipeIDs then
        return {}, { resourcefulness_pct = 0, multicraft_pct = 0, ingenuity_pct = 0 }
    end
    local recipeIDs = SafeCall(C_TradeSkillUI.GetAllRecipeIDs)
    if type(recipeIDs) ~= "table" then
        return {}, { resourcefulness_pct = 0, multicraft_pct = 0, ingenuity_pct = 0 }
    end

    local captured = {}
    local maxStats = { resourcefulness_pct = 0, multicraft_pct = 0, ingenuity_pct = 0 }

    for _, recipeID in ipairs(recipeIDs) do
        local rInfo = SafeCall(C_TradeSkillUI.GetRecipeInfo, recipeID)
        if rInfo and not rInfo.isDummyRecipe and not rInfo.isGatheringRecipe then
            local schematic = SafeCall(C_TradeSkillUI.GetRecipeSchematic, recipeID, false)
            local opInfo = SafeCall(C_TradeSkillUI.GetCraftingOperationInfo, recipeID, {}, nil, false)
            local rStats = ExtractBonusStats(opInfo)

            if rStats.resourcefulness_pct > maxStats.resourcefulness_pct then
                maxStats.resourcefulness_pct = rStats.resourcefulness_pct
            end
            if rStats.multicraft_pct > maxStats.multicraft_pct then
                maxStats.multicraft_pct = rStats.multicraft_pct
            end
            if rStats.ingenuity_pct > maxStats.ingenuity_pct then
                maxStats.ingenuity_pct = rStats.ingenuity_pct
            end

            local slots = {}
            if schematic and type(schematic.reagentSlotSchematics) == "table" then
                for idx, slot in ipairs(schematic.reagentSlotSchematics) do
                    local isRequired = (slot.required == true) or (slot.reagentType == 1)
                    local qtyReq = tonumber(slot.quantityRequired) or 0
                    if qtyReq > 0 and type(slot.reagents) == "table" then
                        local candIDs = {}
                        for _, reag in ipairs(slot.reagents) do
                            if reag.itemID and reag.itemID > 0 then
                                table.insert(candIDs, reag.itemID)
                            end
                        end
                        if #candIDs > 0 then
                            local slotName = ""
                            if slot.slotInfo and slot.slotInfo.slotText then
                                slotName = StripMarkup(slot.slotInfo.slotText)
                            end
                            table.insert(slots, {
                                slot_index = idx,
                                required = isRequired and true or false,
                                quantity_required = qtyReq,
                                slot_name = slotName,
                                candidate_item_ids = candIDs,
                            })
                        end
                    end
                end
            end

            local sourceText = ""
            if C_TradeSkillUI.GetRecipeSourceText then
                sourceText = StripMarkup(SafeCall(C_TradeSkillUI.GetRecipeSourceText, recipeID) or "")
            end

            table.insert(captured, {
                recipe_id = recipeID,
                name = StripMarkup(rInfo.name or ("Recipe #" .. tostring(recipeID))),
                learned = (rInfo.learned == true),
                source_text = sourceText,
                output_item_id = (schematic and tonumber(schematic.outputItemID)) or 0,
                quantity_min = (schematic and tonumber(schematic.quantityMin)) or 1,
                quantity_max = (schematic and tonumber(schematic.quantityMax)) or 1,
                concentration_cost = rStats.concentration_cost,
                skill = rStats.skill,
                difficulty = rStats.difficulty,
                slots = slots,
            })
        end
    end

    return captured, maxStats
end

local function ScanOpenProfession(silent)
    if not C_TradeSkillUI or not C_TradeSkillUI.IsTradeSkillReady then
        return false
    end
    if not SafeCall(C_TradeSkillUI.IsTradeSkillReady) then
        return false
    end
    if SafeCall(C_TradeSkillUI.IsTradeSkillLinked) or SafeCall(C_TradeSkillUI.IsTradeSkillGuild) then
        return false
    end

    local childInfo = SafeCall(C_TradeSkillUI.GetChildProfessionInfo)
    local baseInfo = SafeCall(C_TradeSkillUI.GetBaseProfessionInfo)
    local activeInfo = (childInfo and childInfo.professionID and childInfo.professionID > 0)
        and childInfo
        or baseInfo
    if not activeInfo or not activeInfo.professionID or activeInfo.professionID == 0 then
        return false
    end

    EnsureDB()
    local charKey, charName, realmName = GetCharacterKey()
    local _, classFile = UnitClass("player")
    local charEntry = HaWowAhCompanionDB.characters[charKey] or {}
    charEntry.character_key = charKey
    charEntry.name = charName
    charEntry.realm = realmName
    charEntry.region = GetCurrentRegionName and GetCurrentRegionName() or "EU"
    charEntry.class_name = classFile or "UNKNOWN"
    charEntry.level = UnitLevel("player") or 0
    charEntry.updated_at = GetServerTime()
    charEntry.professions = charEntry.professions or {}

    local skillLineID = tonumber(activeInfo.professionID)
    local profName = StripMarkup(
        (baseInfo and baseInfo.professionName) or activeInfo.professionName or ("Profession #" .. tostring(skillLineID))
    )
    local skillTierName = StripMarkup(activeInfo.professionName or profName)

    local conc = CaptureConcentration(skillLineID)
    local unspentKP, specNodes = CaptureKnowledgeTree(skillLineID)
    local recipes, profStats = CaptureRecipes(skillLineID)

    charEntry.professions[skillLineID] = {
        skill_line_id = skillLineID,
        profession_name = profName,
        skill_tier_name = skillTierName,
        skill_level = tonumber(activeInfo.skillLevel) or 0,
        max_skill_level = tonumber(activeInfo.maxSkillLevel) or 0,
        skill_modifier = tonumber(activeInfo.skillModifier) or 0,
        concentration = conc,
        unspent_kp = unspentKP,
        resourcefulness_pct = profStats.resourcefulness_pct,
        multicraft_pct = profStats.multicraft_pct,
        ingenuity_pct = profStats.ingenuity_pct,
        recipes = recipes,
        spec_nodes = specNodes,
        captured_at = GetServerTime(),
    }
    HaWowAhCompanionDB.characters[charKey] = charEntry

    if not silent then
        local concText = conc and (tostring(conc.quantity) .. "/" .. tostring(conc.max_quantity)) or "n/a"
        print(
            string.format(
                "|cff38bdf8[ha-wow-ah]|r Captured %s (%s): %d recipes, %d KP nodes (%d unspent), Conc %s. /reload or logout to save.",
                charKey,
                skillTierName,
                #recipes,
                #specNodes,
                unspentKP,
                concText
            )
        )
    end
    return true
end

local function ScheduleScan()
    if pendingScanTimer then
        pendingScanTimer:Cancel()
    end
    pendingScanTimer = C_Timer.NewTimer(0.6, function()
        pendingScanTimer = nil
        ScanOpenProfession(false)
    end)
end

frame:RegisterEvent("ADDON_LOADED")
frame:RegisterEvent("TRADE_SKILL_SHOW")
frame:RegisterEvent("TRADE_SKILL_LIST_UPDATE")
frame:RegisterEvent("TRAIT_CONFIG_UPDATED")
frame:RegisterEvent("CURRENCY_DISPLAY_UPDATE")

frame:SetScript("OnEvent", function(_, event, arg1)
    if event == "ADDON_LOADED" and arg1 == ADDON_NAME then
        EnsureDB()
    elseif event == "TRADE_SKILL_SHOW" or event == "TRADE_SKILL_LIST_UPDATE" or event == "TRAIT_CONFIG_UPDATED" then
        ScheduleScan()
    elseif event == "CURRENCY_DISPLAY_UPDATE" then
        -- Silently refresh concentration if a profession window is currently open
        if C_TradeSkillUI and SafeCall(C_TradeSkillUI.IsTradeSkillReady) then
            ScanOpenProfession(true)
        end
    end
end)

SLASH_HAWOWAH1 = "/hawow"
SlashCmdList["HAWOWAH"] = function(msg)
    local cmd = (msg or ""):lower():gsub("^%s+", ""):gsub("%s+$", "")
    if cmd == "scan" or cmd == "" then
        if not ScanOpenProfession(false) then
            print("|cff38bdf8[ha-wow-ah]|r Open a profession window first, then run /hawow scan (it also scans automatically when you open a profession).")
        end
    elseif cmd == "status" then
        EnsureDB()
        local count = 0
        for charKey, ch in pairs(HaWowAhCompanionDB.characters) do
            local profs = {}
            for _, p in pairs(ch.professions or {}) do
                local c = p.concentration and (p.concentration.quantity .. "/" .. p.concentration.max_quantity) or "n/a"
                table.insert(profs, string.format("%s (Conc %s, %d KP)", p.profession_name, c, p.unspent_kp or 0))
            end
            count = count + 1
            print(string.format("|cff38bdf8[ha-wow-ah]|r %s: %s", charKey, table.concat(profs, " | ")))
        end
        if count == 0 then
            print("|cff38bdf8[ha-wow-ah]|r No characters scanned yet. Open each profession window once.")
        end
    else
        print("|cff38bdf8[ha-wow-ah]|r Commands: /hawow scan | /hawow status")
    end
end
