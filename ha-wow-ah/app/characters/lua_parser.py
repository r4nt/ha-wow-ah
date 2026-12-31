"""Safe pure-Python recursive-descent parser for WoW SavedVariables Lua files (zero eval)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

MAX_LUA_BYTES = 25 * 1024 * 1024  # 25 MiB safety cap
MAX_PARSE_DEPTH = 32


class LuaParseError(ValueError):
    """Raised when a SavedVariables Lua file is malformed or exceeds safety bounds."""


class _LuaParser:
    """Minimal strict parser for WoW SavedVariables assignments (`VarName = { ... }`)."""

    def __init__(self, text: str) -> None:
        self._s = text
        self._n = len(text)
        self._i = 0

    def _skip_ws_and_comments(self) -> None:
        s, n = self._s, self._n
        while self._i < n:
            ch = s[self._i]
            if ch in " \t\r\n\ufeff":
                self._i += 1
            elif ch == "-" and self._i + 1 < n and s[self._i + 1] == "-":
                self._i += 2
                if self._i + 1 < n and s[self._i : self._i + 2] == "[[":
                    end = s.find("]]", self._i + 2)
                    self._i = n if end == -1 else end + 2
                else:
                    end = s.find("\n", self._i)
                    self._i = n if end == -1 else end + 1
            else:
                break

    def parse_assignments(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            self._skip_ws_and_comments()
            if self._i >= self._n:
                break
            ident = self._parse_ident()
            self._skip_ws_and_comments()
            if self._i >= self._n or self._s[self._i] != "=":
                raise LuaParseError(f"Expected '=' after identifier {ident!r} at pos {self._i}")
            self._i += 1
            result[ident] = self._parse_value(depth=0)
            self._skip_ws_and_comments()
            if self._i < self._n and self._s[self._i] == ";":
                self._i += 1
        return result

    def _parse_ident(self) -> str:
        start = self._i
        if start >= self._n or not (self._s[start].isalpha() or self._s[start] == "_"):
            raise LuaParseError(f"Expected identifier at pos {start}")
        self._i += 1
        while self._i < self._n and (self._s[self._i].isalnum() or self._s[self._i] == "_"):
            self._i += 1
        return self._s[start : self._i]

    def _parse_value(self, *, depth: int) -> Any:
        if depth > MAX_PARSE_DEPTH:
            raise LuaParseError("Maximum Lua table nesting depth exceeded")
        self._skip_ws_and_comments()
        if self._i >= self._n:
            raise LuaParseError("Unexpected EOF while parsing Lua value")
        ch = self._s[self._i]
        if ch == "{":
            return self._parse_table(depth=depth + 1)
        if ch in ('"', "'"):
            return self._parse_string()
        if (
            ch == "-"
            or ch.isdigit()
            or (ch == "." and self._i + 1 < self._n and self._s[self._i + 1].isdigit())
        ):
            return self._parse_number()
        ident = self._parse_ident()
        if ident == "true":
            return True
        if ident == "false":
            return False
        if ident == "nil":
            return None
        raise LuaParseError(f"Unsupported Lua literal {ident!r} at pos {self._i}")

    def _parse_string(self) -> str:
        quote = self._s[self._i]
        self._i += 1
        out: list[str] = []
        s, n = self._s, self._n
        while self._i < n:
            ch = s[self._i]
            self._i += 1
            if ch == quote:
                return "".join(out)
            if ch == "\\":
                if self._i >= n:
                    raise LuaParseError("Unterminated escape sequence in Lua string")
                esc = s[self._i]
                self._i += 1
                if esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc in ("\\", '"', "'"):
                    out.append(esc)
                elif esc.isdigit():
                    # Lua decimal escape \ddd (up to 3 digits)
                    digits = esc
                    for _ in range(2):
                        if self._i < n and s[self._i].isdigit():
                            digits += s[self._i]
                            self._i += 1
                        else:
                            break
                    out.append(chr(int(digits)))
                else:
                    out.append(esc)
            else:
                out.append(ch)
        raise LuaParseError("Unterminated Lua string literal")

    def _parse_number(self) -> int | float:
        start = self._i
        s, n = self._s, self._n
        if self._i < n and s[self._i] == "-":
            self._i += 1
        has_dot_or_exp = False
        while self._i < n and s[self._i].isdigit():
            self._i += 1
        if self._i < n and s[self._i] == ".":
            has_dot_or_exp = True
            self._i += 1
            while self._i < n and s[self._i].isdigit():
                self._i += 1
        if self._i < n and s[self._i] in "eE":
            has_dot_or_exp = True
            self._i += 1
            if self._i < n and s[self._i] in "+-":
                self._i += 1
            while self._i < n and s[self._i].isdigit():
                self._i += 1
        raw = s[start : self._i]
        try:
            return float(raw) if has_dot_or_exp else int(raw)
        except ValueError as exc:
            raise LuaParseError(f"Invalid Lua number {raw!r} at pos {start}") from exc

    def _parse_table(self, *, depth: int) -> dict[Any, Any] | list[Any]:
        self._i += 1  # consume '{'
        entries: list[tuple[Any | None, Any]] = []
        s, n = self._s, self._n
        while True:
            self._skip_ws_and_comments()
            if self._i >= n:
                raise LuaParseError("Unterminated Lua table '{'")
            if s[self._i] == "}":
                self._i += 1
                break

            key: Any | None = None
            if s[self._i] == "[":
                self._i += 1
                key = self._parse_value(depth=depth + 1)
                self._skip_ws_and_comments()
                if self._i >= n or s[self._i] != "]":
                    raise LuaParseError(f"Expected ']' in table key at pos {self._i}")
                self._i += 1
                self._skip_ws_and_comments()
                if self._i >= n or s[self._i] != "=":
                    raise LuaParseError(f"Expected '=' after table key at pos {self._i}")
                self._i += 1
                val = self._parse_value(depth=depth + 1)
                entries.append((key, val))
            else:
                saved = self._i
                if s[self._i].isalpha() or s[self._i] == "_":
                    ident = self._parse_ident()
                    self._skip_ws_and_comments()
                    if self._i < n and s[self._i] == "=":
                        self._i += 1
                        val = self._parse_value(depth=depth + 1)
                        entries.append((ident, val))
                    else:
                        self._i = saved
                        val = self._parse_value(depth=depth + 1)
                        entries.append((None, val))
                else:
                    val = self._parse_value(depth=depth + 1)
                    entries.append((None, val))

            self._skip_ws_and_comments()
            if self._i < n and s[self._i] in (",", ";"):
                self._i += 1

        if not entries:
            return {}
        if all(k is None for k, _ in entries):
            return [v for _, v in entries]
        out: dict[Any, Any] = {}
        seq_idx = 1
        for k, v in entries:
            if k is None:
                out[seq_idx] = v
                seq_idx += 1
            else:
                out[k] = v
        return out


def parse_savedvariables_lua(raw_text: str) -> dict[str, Any]:
    if len(raw_text.encode("utf-8")) > MAX_LUA_BYTES:
        raise LuaParseError("SavedVariables file exceeds 25 MiB safety limit")
    return _LuaParser(raw_text).parse_assignments()


class ImportedReagentSlot(BaseModel):
    slot_index: int
    required: bool = True
    quantity_required: int = Field(gt=0)
    slot_name: str = ""
    candidate_item_ids: list[int] = Field(default_factory=list)


class ImportedRecipe(BaseModel):
    recipe_id: int = Field(gt=0)
    name: str
    learned: bool = False
    source_text: str = ""
    output_item_id: int = 0
    quantity_min: float = 1.0
    quantity_max: float = 1.0
    concentration_cost: int = 0
    skill: int = 0
    difficulty: int = 0
    slots: list[ImportedReagentSlot] = Field(default_factory=list)


class ImportedSpecPerk(BaseModel):
    perk_id: int = 0
    unlock_rank: int = 0
    unlocked: bool = False
    description: str = ""


class ImportedSpecNode(BaseModel):
    tab_id: int
    tab_name: str
    node_id: int
    parent_node_id: int = 0
    name: str
    description: str = ""
    current_rank: int = 0
    max_rank: int = 0
    is_unlocked: bool = False
    perks: list[ImportedSpecPerk] = Field(default_factory=list)


class ImportedProfession(BaseModel):
    skill_line_id: int = Field(gt=0)
    profession_name: str
    skill_tier_name: str = ""
    skill_level: int = 0
    max_skill_level: int = 0
    skill_modifier: int = 0
    concentration_qty: int | None = None
    concentration_max: int = 1000
    recharge_cycle_ms: int = 0
    recharge_amount: int = 0
    concentration_captured_at: datetime | None = None
    unspent_kp: int = 0
    resourcefulness_pct: float = 0.0
    multicraft_pct: float = 0.0
    ingenuity_pct: float = 0.0
    recipes: list[ImportedRecipe] = Field(default_factory=list)
    spec_nodes: list[ImportedSpecNode] = Field(default_factory=list)


class ImportedCharacter(BaseModel):
    character_key: str
    name: str
    realm: str
    region: str = "EU"
    class_name: str = "UNKNOWN"
    level: int = 0
    updated_at: datetime
    professions: list[ImportedProfession] = Field(default_factory=list)


def _as_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, dict):
        return [v for _, v in sorted(val.items(), key=lambda kv: str(kv[0]))]
    return []


def _ts_to_dt(ts: Any) -> datetime:
    try:
        val = int(ts)
        if val > 0:
            return datetime.fromtimestamp(val, tz=UTC)
    except (TypeError, ValueError):
        pass
    return datetime.now(UTC)


def parse_companion_db(raw_lua: str) -> list[ImportedCharacter]:
    """Parse HaWowAhCompanion.lua into validated character/profession/recipe/KP models."""
    assignments = parse_savedvariables_lua(raw_lua)
    root = assignments.get("HaWowAhCompanionDB")
    if not isinstance(root, dict):
        raise LuaParseError("File does not contain a 'HaWowAhCompanionDB = { ... }' table")
    raw_chars = root.get("characters")
    if not isinstance(raw_chars, dict):
        return []

    characters: list[ImportedCharacter] = []
    for char_key, cdata in raw_chars.items():
        if not isinstance(cdata, dict):
            continue
        raw_profs = cdata.get("professions")
        profs: list[ImportedProfession] = []
        if isinstance(raw_profs, dict):
            for sl_key, pdata in raw_profs.items():
                if not isinstance(pdata, dict):
                    continue
                sl_id = int(pdata.get("skill_line_id") or sl_key or 0)
                if sl_id <= 0:
                    continue
                conc = pdata.get("concentration")
                conc_qty: int | None = None
                conc_max = 1000
                conc_cycle = 0
                conc_amt = 0
                conc_at: datetime | None = None
                if isinstance(conc, dict):
                    conc_qty = int(conc.get("quantity") or 0)
                    conc_max = int(conc.get("max_quantity") or 1000)
                    conc_cycle = int(conc.get("recharging_cycle_duration_ms") or 0)
                    conc_amt = int(conc.get("recharging_amount_per_cycle") or 0)
                    conc_at = _ts_to_dt(conc.get("captured_at") or pdata.get("captured_at"))

                recipes: list[ImportedRecipe] = []
                for rdata in _as_list(pdata.get("recipes")):
                    if not isinstance(rdata, dict) or not rdata.get("recipe_id"):
                        continue
                    slots: list[ImportedReagentSlot] = []
                    for sdata in _as_list(rdata.get("slots")):
                        if not isinstance(sdata, dict):
                            continue
                        qty_req = int(sdata.get("quantity_required") or 0)
                        cands = [
                            int(x) for x in _as_list(sdata.get("candidate_item_ids")) if int(x) > 0
                        ]
                        if qty_req > 0 and cands:
                            slots.append(
                                ImportedReagentSlot(
                                    slot_index=int(sdata.get("slot_index") or len(slots) + 1),
                                    required=bool(sdata.get("required", True)),
                                    quantity_required=qty_req,
                                    slot_name=str(sdata.get("slot_name") or ""),
                                    candidate_item_ids=cands,
                                )
                            )
                    recipes.append(
                        ImportedRecipe(
                            recipe_id=int(rdata["recipe_id"]),
                            name=str(rdata.get("name") or f"Recipe #{rdata['recipe_id']}"),
                            learned=bool(rdata.get("learned", False)),
                            source_text=str(rdata.get("source_text") or "").strip(),
                            output_item_id=int(rdata.get("output_item_id") or 0),
                            quantity_min=float(rdata.get("quantity_min") or 1.0),
                            quantity_max=float(rdata.get("quantity_max") or 1.0),
                            concentration_cost=int(rdata.get("concentration_cost") or 0),
                            skill=int(rdata.get("skill") or 0),
                            difficulty=int(rdata.get("difficulty") or 0),
                            slots=slots,
                        )
                    )

                nodes: list[ImportedSpecNode] = []
                for ndata in _as_list(pdata.get("spec_nodes")):
                    if not isinstance(ndata, dict) or not ndata.get("node_id"):
                        continue
                    perks = [
                        ImportedSpecPerk(
                            perk_id=int(pk.get("perk_id") or 0),
                            unlock_rank=int(pk.get("unlock_rank") or 0),
                            unlocked=bool(pk.get("unlocked", False)),
                            description=str(pk.get("description") or ""),
                        )
                        for pk in _as_list(ndata.get("perks"))
                        if isinstance(pk, dict)
                    ]
                    nodes.append(
                        ImportedSpecNode(
                            tab_id=int(ndata.get("tab_id") or 0),
                            tab_name=str(ndata.get("tab_name") or "Specialization"),
                            node_id=int(ndata["node_id"]),
                            parent_node_id=int(ndata.get("parent_node_id") or 0),
                            name=str(ndata.get("name") or f"Node #{ndata['node_id']}"),
                            description=str(ndata.get("description") or ""),
                            current_rank=int(ndata.get("current_rank") or 0),
                            max_rank=int(ndata.get("max_rank") or 0),
                            is_unlocked=bool(ndata.get("is_unlocked", False)),
                            perks=perks,
                        )
                    )

                profs.append(
                    ImportedProfession(
                        skill_line_id=sl_id,
                        profession_name=str(pdata.get("profession_name") or f"Prof #{sl_id}"),
                        skill_tier_name=str(pdata.get("skill_tier_name") or ""),
                        skill_level=int(pdata.get("skill_level") or 0),
                        max_skill_level=int(pdata.get("max_skill_level") or 0),
                        skill_modifier=int(pdata.get("skill_modifier") or 0),
                        concentration_qty=conc_qty,
                        concentration_max=conc_max,
                        recharge_cycle_ms=conc_cycle,
                        recharge_amount=conc_amt,
                        concentration_captured_at=conc_at,
                        unspent_kp=int(pdata.get("unspent_kp") or 0),
                        resourcefulness_pct=float(pdata.get("resourcefulness_pct") or 0.0),
                        multicraft_pct=float(pdata.get("multicraft_pct") or 0.0),
                        ingenuity_pct=float(pdata.get("ingenuity_pct") or 0.0),
                        recipes=recipes,
                        spec_nodes=nodes,
                    )
                )

        characters.append(
            ImportedCharacter(
                character_key=str(cdata.get("character_key") or char_key),
                name=str(cdata.get("name") or str(char_key).split("-")[0]),
                realm=str(cdata.get("realm") or ""),
                region=str(cdata.get("region") or "EU"),
                class_name=str(cdata.get("class_name") or "UNKNOWN"),
                level=int(cdata.get("level") or 0),
                updated_at=_ts_to_dt(cdata.get("updated_at")),
                professions=profs,
            )
        )
    return characters
