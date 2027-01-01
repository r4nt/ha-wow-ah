"""Home Assistant Ingress Web UI (:8109, server-rendered Jinja2 + inline SVG charts, zero CDN)."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.blizzard.client import BlizzardAPIError, BlizzardClient
from app.characters.lua_parser import MAX_LUA_BYTES, LuaParseError, parse_companion_db
from app.config import Settings
from app.db.repositories import IngestorRepository, MarketReadRepository
from app.domain.models import ShuffleRuleInput, format_gold, opportunity_roi_time_sort_key
from app.scheduler.runner import MarketSyncOrchestrator
from app.security.auth import (
    ensure_ingress_origin,
    ensure_same_origin_post,
    sanitize_ingress_base_path,
)
from app.security.vault import AgentTokenManager, BlizzardCredentialStore, CompanionTokenManager

APP_DIR = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

_INGRESS_CSP = (
    "default-src 'self'; script-src 'none'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
)


def _fmt_dt(val: Any) -> str:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M UTC")
    return str(val) if val else "Never"


def _build_svg_price_chart(hourly: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Compute coordinates for a pure server-rendered SVG ask-vs-proven-sales chart."""
    if len(hourly) < 2:
        return None
    w, h = 760, 210
    pad_l, pad_r, pad_t, pad_b = 64, 16, 16, 28
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    prices: list[int] = []
    for row in hourly:
        for k in (
            "min_copper",
            "p50_copper",
            "p75_copper",
            "t1_p50_copper",
            "t1_min_copper",
            "t1_max_copper",
        ):
            v = row.get(k)
            if v is not None and int(v) > 0:
                prices.append(int(v))
    if not prices:
        return None

    y_min = min(prices)
    y_max = max(prices)
    if y_max <= y_min:
        y_max = y_min + 100
    span = y_max - y_min
    y_lo = max(0, int(y_min - span * 0.08))
    y_hi = int(y_max + span * 0.08)

    n = len(hourly)

    def _x(idx: int) -> float:
        return round(pad_l + (idx / max(1, n - 1)) * plot_w, 1)

    def _y(val: int) -> float:
        ratio = (val - y_lo) / max(1, y_hi - y_lo)
        return round(pad_t + plot_h * (1.0 - ratio), 1)

    ask_min_pts = " ".join(f"{_x(i)},{_y(int(r['min_copper']))}" for i, r in enumerate(hourly))
    ask_p50_pts = " ".join(f"{_x(i)},{_y(int(r['p50_copper']))}" for i, r in enumerate(hourly))
    t1_dots = [
        {
            "x": _x(i),
            "y": _y(int(r["t1_p50_copper"])),
            "y_lo": _y(int(r["t1_min_copper"] or r["t1_p50_copper"])),
            "y_hi": _y(int(r["t1_max_copper"] or r["t1_p50_copper"])),
            "title": (
                f"{_fmt_dt(r['bucket_at'])}: T1 proven p50={format_gold(r['t1_p50_copper'])} "
                f"({r['t1_sales_count']} fills, {r['t1_units_sold']} units)"
            ),
        }
        for i, r in enumerate(hourly)
        if r.get("t1_p50_copper")
    ]
    y_ticks = [
        {"y": _y(val), "label": format_gold(val)} for val in (y_hi, int((y_hi + y_lo) / 2), y_lo)
    ]
    return {
        "width": w,
        "height": h,
        "ask_min_pts": ask_min_pts,
        "ask_p50_pts": ask_p50_pts,
        "t1_dots": t1_dots,
        "y_ticks": y_ticks,
        "start_label": _fmt_dt(hourly[0]["bucket_at"]),
        "end_label": _fmt_dt(hourly[-1]["bucket_at"]),
    }


def _ingress_redirect(base: str, path: str, *, msg: str = "", err: str = "") -> RedirectResponse:
    qs: list[str] = []
    if msg:
        qs.append(f"msg={quote(msg)}")
    if err:
        qs.append(f"err={quote(err)}")
    suffix = ("?" + "&".join(qs)) if qs else ""
    return RedirectResponse(url=f"{base}{path}{suffix}", status_code=303)


def create_ingress_app(
    *,
    settings: Settings,
    ingestor_repo: IngestorRepository,
    read_repo: MarketReadRepository,
    orchestrator: MarketSyncOrchestrator,
    blizzard: BlizzardClient,
    cred_store: BlizzardCredentialStore,
    token_manager: AgentTokenManager,
    companion_token_manager: CompanionTokenManager | None = None,
) -> FastAPI:
    app = FastAPI(title="ha-wow-ah Ingress UI", docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["gold"] = format_gold
    templates.env.filters["dt"] = _fmt_dt

    class _IngressGuardMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
            if request.url.path != "/health":
                ensure_ingress_origin(request, settings)
                if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
                    ensure_same_origin_post(request)
            response = await call_next(request)
            response.headers["Content-Security-Policy"] = _INGRESS_CSP
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

    app.add_middleware(_IngressGuardMiddleware)

    def _ctx(request: Request, active_tab: str, **extra: Any) -> dict[str, Any]:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        return {
            "request": request,
            "base": base,
            "active_tab": active_tab,
            "msg": request.query_params.get("msg", ""),
            "err": request.query_params.get("err", ""),
            "syncing": orchestrator.is_syncing(),
            "blizzard_configured": cred_store.is_configured(),
            **extra,
        }

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "surface": "ingress_ui"}

    @app.get("/static/app.css")
    async def static_css() -> Response:
        css_path = STATIC_DIR / "app.css"
        if not css_path.is_file():
            raise HTTPException(status_code=404, detail="Not found")
        return Response(
            content=css_path.read_text(encoding="utf-8"),
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> HTMLResponse:
        overview = await read_repo.get_market_overview()
        opps = await read_repo.get_dashboard_opportunities(per_strategy=6)
        raw_groups = [
            {
                "key": "concentration",
                "title": "Verified Concentration Crafts (2-Minute Sessions Every 4 Days)",
                "items": opps["concentration"],
                "empty_msg": (
                    "No Concentration recipes with 100% verified reagent costs yet — "
                    "Blizzard's web API omits slotted reagent quantities. Open Next Actions "
                    "to see which professions to scan in-game first."
                ),
            },
            {
                "key": "hard_floors",
                "title": "Risk-Free Hard Floors & Deterministic Shuffles",
                "items": opps["hard_floors"],
                "empty_msg": "No below-vendor items or profitable shuffles right now.",
            },
            {
                "key": "arbitrage",
                "title": "Cross-Realm EU Warband Bank Arbitrage (Bulk-Depth & Velocity Capped)",
                "items": opps["arbitrage"],
                "empty_msg": (
                    "No cross-realm deals meeting strict EU coverage, <=21d clear time, "
                    "& >=1,500g batch profit thresholds."
                ),
            },
            {
                "key": "commodity_cycles",
                "title": "Commodity Cycles & Dip-Buying (Tier-1 Proven Partial-Stack Sales Only)",
                "items": opps["commodity_cycles"],
                "empty_msg": "Waiting for more hourly snapshots to accumulate Tier-1 proven sales.",
            },
            {
                "key": "crafting",
                "title": "Standard Crafting Profit Ranges (0% Proc Conservative Baseline)",
                "items": opps["crafting"],
                "empty_msg": (
                    "No profitable crafts at 0% Resourcefulness/Multicraft baseline "
                    "(import HaWowAhCompanion.lua on /characters to unlock exact schematics)."
                ),
            },
        ]
        for grp in raw_groups:
            grp_items = list(grp["items"])
            grp_items.sort(key=opportunity_roi_time_sort_key, reverse=True)
            grp["items"] = grp_items
            grp["best_tv"] = grp_items[0].time_value if grp_items else None
            grp["_sort_key"] = (
                (True, *opportunity_roi_time_sort_key(grp_items[0]))
                if grp_items
                else (False, False, -1, -1, 0.0, 0)
            )
        raw_groups.sort(key=lambda g: g["_sort_key"], reverse=True)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            _ctx(request, "dashboard", overview=overview, opps=opps, dashboard_groups=raw_groups),
        )

    @app.get("/next-actions", response_class=HTMLResponse)
    async def next_actions_page(
        request: Request,
        include_ru_realms: bool = Query(default=False),
    ) -> HTMLResponse:
        actions = await read_repo.get_next_actions(include_ru_realms=include_ru_realms)
        return templates.TemplateResponse(
            request,
            "next_actions.html",
            _ctx(request, "next_actions", actions=actions, include_ru_realms=include_ru_realms),
        )

    @app.get("/commodities", response_class=HTMLResponse)
    async def commodities_page(
        request: Request,
        q: str = Query(default="", max_length=120),
        days: int = Query(default=14, ge=3, le=60),
        min_trades: int = Query(default=12, ge=3, le=500),
        min_roi: float = Query(default=8.0, ge=1.0, le=500.0),
    ) -> HTMLResponse:
        cycles = await read_repo.find_commodity_cycle_opportunities(
            days=days,
            min_proven_trades=min_trades,
            min_median_roi_pct=min_roi,
            min_batch_profit_gold=25,
            limit=40,
        )
        items = await read_repo.search_items(query=q, commodities_only=True, limit=40)
        return templates.TemplateResponse(
            request,
            "commodities.html",
            _ctx(
                request,
                "commodities",
                cycles=cycles,
                items=items,
                q=q,
                days=days,
                min_trades=min_trades,
                min_roi=min_roi,
            ),
        )

    @app.get("/item/{item_id}", response_class=HTMLResponse)
    async def item_detail(
        request: Request,
        item_id: int,
        days: int = Query(default=14, ge=1, le=90),
    ) -> HTMLResponse:
        stats = await read_repo.get_item_statistics(item_id, days=days)
        chart = _build_svg_price_chart(stats["hourly_history"])
        return templates.TemplateResponse(
            request,
            "item_detail.html",
            _ctx(request, "commodities", stats=stats, chart=chart, days=days),
        )

    @app.get("/crafting", response_class=HTMLResponse)
    async def crafting_page(
        request: Request,
        resourcefulness_pct: float = Query(default=0.0, ge=0.0, le=60.0),
        multicraft_pct: float = Query(default=0.0, ge=0.0, le=60.0),
        concentration_cost: int = Query(default=150, ge=10, le=1000),
        batch_crafts: int = Query(default=10, ge=1, le=500),
    ) -> HTMLResponse:
        res = await read_repo.find_crafting_opportunities(
            resourcefulness_pct=resourcefulness_pct,
            multicraft_pct=multicraft_pct,
            default_concentration_cost=concentration_cost,
            batch_crafts=batch_crafts,
            limit=40,
        )
        tree_rankings = await read_repo.get_profession_tree_rankings(
            default_concentration_cost=concentration_cost,
        )
        return templates.TemplateResponse(
            request,
            "crafting.html",
            _ctx(
                request,
                "crafting",
                concentration_opps=res["concentration"],
                crafting_opps=res["crafting"],
                tree_rankings=tree_rankings,
                resourcefulness_pct=resourcefulness_pct,
                multicraft_pct=multicraft_pct,
                concentration_cost=concentration_cost,
                batch_crafts=batch_crafts,
            ),
        )

    @app.get("/characters", response_class=HTMLResponse)
    async def characters_page(request: Request) -> HTMLResponse:
        plans = await read_repo.get_character_action_plans()
        kp_advice = await read_repo.get_knowledge_investment_advice()
        return templates.TemplateResponse(
            request,
            "characters.html",
            _ctx(
                request,
                "characters",
                plans=plans,
                kp_advice=kp_advice,
                sync_token_prefix=(
                    companion_token_manager.get_token_prefix() if companion_token_manager else None
                ),
                new_sync_token=None,
                settings=settings,
            ),
        )

    @app.post("/characters/sync-token/rotate", response_class=HTMLResponse)
    async def rotate_companion_sync_token(request: Request) -> HTMLResponse:
        if companion_token_manager is None:
            raise HTTPException(
                status_code=503, detail="Companion upload token manager unavailable"
            )
        plaintext = companion_token_manager.rotate_token()
        plans = await read_repo.get_character_action_plans()
        kp_advice = await read_repo.get_knowledge_investment_advice()
        return templates.TemplateResponse(
            request,
            "characters.html",
            _ctx(
                request,
                "characters",
                plans=plans,
                kp_advice=kp_advice,
                sync_token_prefix=companion_token_manager.get_token_prefix(),
                new_sync_token=plaintext,
                settings=settings,
                msg=(
                    "Generated new COMPANION_UPLOAD_TOKEN — copy it now, it will not be shown "
                    "again."
                ),
            ),
        )

    @app.post("/characters/sync-token/revoke")
    async def revoke_companion_sync_token(request: Request) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        if companion_token_manager is None:
            return _ingress_redirect(
                base, "/characters", err="Companion upload token manager unavailable"
            )
        companion_token_manager.revoke_token()
        return _ingress_redirect(
            base, "/characters", msg="Revoked COMPANION_UPLOAD_TOKEN; automated uploads disabled."
        )

    @app.post("/characters/import")
    async def import_characters_lua(
        request: Request,
        lua_file: UploadFile = File(...),  # noqa: B008
    ) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        raw_bytes = await lua_file.read(MAX_LUA_BYTES + 1)
        if len(raw_bytes) > MAX_LUA_BYTES:
            return _ingress_redirect(base, "/characters", err="Uploaded file exceeds 25 MiB limit")
        try:
            chars = parse_companion_db(raw_bytes.decode("utf-8", errors="replace"))
            stats = await ingestor_repo.import_companion_characters(chars)
        except LuaParseError as exc:
            return _ingress_redirect(base, "/characters", err=f"Invalid Lua file: {exc}")
        return _ingress_redirect(
            base,
            "/characters",
            msg=(
                f"Imported {stats['characters_imported']} character(s), "
                f"{stats['professions_imported']} profession(s), "
                f"{stats['recipes_imported']} recipe(s), "
                f"{stats['spec_nodes_imported']} KP node(s), "
                f"{stats['schematics_upgraded']} exact schematic(s)"
            ),
        )

    @app.get("/characters/addon.zip")
    async def download_companion_addon_zip() -> Response:
        addon_dir: Path | None = None
        for candidate in (
            APP_DIR.parent / "addon" / "HaWowAhCompanion",
            APP_DIR.parents[1] / "addon" / "HaWowAhCompanion",
        ):
            if candidate.is_dir():
                addon_dir = candidate
                break
        if addon_dir is None:
            raise HTTPException(status_code=404, detail="Addon directory not found")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(addon_dir.rglob("*")):
                if file_path.is_file():
                    arcname = f"HaWowAhCompanion/{file_path.relative_to(addon_dir).as_posix()}"
                    zf.write(file_path, arcname)
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="HaWowAhCompanion.zip"'},
        )

    @app.get("/arbitrage", response_class=HTMLResponse)
    async def arbitrage_page(
        request: Request,
        min_realms: int = Query(default=10, ge=5, le=80),
        min_vanished: int = Query(default=5, ge=2, le=100),
        min_profit_gold: int = Query(default=1500, ge=100, le=1_000_000),
        min_roi: float = Query(default=20.0, ge=5.0, le=500.0),
        max_sell_days: int = Query(default=21, ge=3, le=90),
        include_ru_realms: bool = Query(default=False),
    ) -> HTMLResponse:
        arb = await read_repo.find_arbitrage_opportunities(
            min_realms=min_realms,
            min_vanished_sales=min_vanished,
            min_median_profit_gold=min_profit_gold,
            min_roi_pct=min_roi,
            max_sell_days=max_sell_days,
            include_ru_realms=include_ru_realms,
            limit=50,
        )
        realms = await read_repo.list_connected_realms()
        probable_sales = await read_repo.list_probable_realm_sales(min_vanished=3, limit=30)
        return templates.TemplateResponse(
            request,
            "arbitrage.html",
            _ctx(
                request,
                "arbitrage",
                arb_opps=arb,
                probable_sales=probable_sales,
                realm_count=len(realms),
                min_realms=min_realms,
                min_vanished=min_vanished,
                min_profit_gold=min_profit_gold,
                min_roi=min_roi,
                max_sell_days=max_sell_days,
                include_ru_realms=include_ru_realms,
            ),
        )

    @app.get("/hard-floors", response_class=HTMLResponse)
    async def hard_floors_page(request: Request) -> HTMLResponse:
        floors = await read_repo.find_hard_floor_opportunities(limit=50)
        rules = await read_repo.list_shuffle_rules()
        return templates.TemplateResponse(
            request,
            "hard_floors.html",
            _ctx(request, "hard_floors", floors=floors, rules=rules),
        )

    @app.post("/hard-floors/rules")
    async def save_shuffle_rule(
        request: Request,
        slug: str = Form(...),
        name: str = Form(...),
        rule_type: str = Form(...),
        input_item_id: int = Form(...),
        input_qty: int = Form(...),
        output_item_id: str = Form(default=""),
        output_qty: float = Form(default=1.0),
        fixed_vendor_gold: str = Form(default=""),
        extra_cost_gold: float = Form(default=0.0),
        notes: str = Form(default=""),
    ) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        try:
            rule = ShuffleRuleInput(
                slug=slug.strip().lower(),
                name=name.strip(),
                rule_type=rule_type.strip(),
                input_item_id=input_item_id,
                input_qty=input_qty,
                output_item_id=int(output_item_id) if output_item_id.strip() else None,
                output_qty=output_qty,
                fixed_vendor_copper=(
                    int(round(float(fixed_vendor_gold) * 10_000))
                    if fixed_vendor_gold.strip()
                    else None
                ),
                extra_copper_cost=int(round(extra_cost_gold * 10_000)),
                notes=notes.strip(),
                enabled=True,
            )
            await ingestor_repo.upsert_shuffle_rule(rule)
        except Exception as exc:
            return _ingress_redirect(base, "/hard-floors", err=f"Invalid shuffle rule: {exc}")
        return _ingress_redirect(base, "/hard-floors", msg=f"Saved shuffle rule '{rule.slug}'")

    @app.post("/hard-floors/rules/{slug}/delete")
    async def delete_shuffle_rule(request: Request, slug: str) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        await ingestor_repo.delete_shuffle_rule(slug)
        return _ingress_redirect(base, "/hard-floors", msg=f"Deleted shuffle rule '{slug}'")

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request) -> HTMLResponse:
        overview = await read_repo.get_market_overview()
        missing_items = await ingestor_repo.count_missing_item_ids()
        return templates.TemplateResponse(
            request,
            "setup.html",
            _ctx(
                request,
                "setup",
                overview=overview,
                missing_items=missing_items,
                rate_stats=blizzard.rate_stats(),
                masked_client_id=cred_store.masked_client_id(),
                agent_token_prefix=token_manager.get_token_prefix(),
                new_agent_token=None,
                settings=settings,
            ),
        )

    @app.post("/setup/blizzard")
    async def save_blizzard_creds(
        request: Request,
        client_id: str = Form(...),
        client_secret: str = Form(...),
        start_sync: str = Form(default=""),
    ) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        try:
            cred_store.save_credentials(client_id, client_secret)
            blizzard.invalidate_token()
            res = await blizzard.test_connection()
        except (ValueError, BlizzardAPIError) as exc:
            return _ingress_redirect(base, "/setup", err=str(exc))

        started_note = ""
        if start_sync == "1":
            orchestrator.spawn_background_task(orchestrator.run_once())
            started_note = " Initial EU AH sync started in background."
        return _ingress_redirect(
            base,
            "/setup",
            msg=(
                f"Battle.net EU credentials verified "
                f"({res['connected_realm_count']} EU connected realms).{started_note}"
            ),
        )

    @app.post("/setup/sync/{scope}")
    async def trigger_sync(request: Request, scope: str) -> RedirectResponse:
        base = sanitize_ingress_base_path(request.headers.get("X-Ingress-Path"))
        if scope == "commodities":
            orchestrator.spawn_background_task(orchestrator.sync_commodities())
            return _ingress_redirect(
                base, "/setup", msg="Started EU Commodities sync in background"
            )
        if scope == "realms":
            orchestrator.spawn_background_task(orchestrator.sync_all_connected_realms())
            return _ingress_redirect(
                base, "/setup", msg="Started EU Connected Realms sync in background"
            )
        if scope == "metadata":

            async def _meta() -> None:
                await orchestrator.sync_connected_realms_index()
                await orchestrator.sync_missing_items(batch_limit=400)
                await orchestrator.sync_professions_and_recipes()

            orchestrator.spawn_background_task(_meta())
            return _ingress_redirect(
                base, "/setup", msg="Started Item/Realm/Recipe metadata refresh in background"
            )
        return _ingress_redirect(base, "/setup", err=f"Unknown sync scope: {scope}")

    @app.post("/setup/agent-token/rotate", response_class=HTMLResponse)
    async def rotate_agent_token(request: Request) -> HTMLResponse:
        plaintext = token_manager.rotate_token()
        overview = await read_repo.get_market_overview()
        missing_items = await ingestor_repo.count_missing_item_ids()
        return templates.TemplateResponse(
            request,
            "setup.html",
            _ctx(
                request,
                "setup",
                overview=overview,
                missing_items=missing_items,
                rate_stats=blizzard.rate_stats(),
                masked_client_id=cred_store.masked_client_id(),
                agent_token_prefix=token_manager.get_token_prefix(),
                new_agent_token=plaintext,
                settings=settings,
                msg="Generated new AGENT_TOKEN — copy it now, it will not be shown again.",
            ),
        )

    return app
