"""Publish HA sensors and notifications via the Home Assistant Supervisor Core API."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)
SUPERVISOR_CORE_API = "http://supervisor/core/api"


class HASupervisorClient:
    """Thin client for HA Supervisor Core API; clean no-op outside HA OS."""

    def __init__(self, settings: Settings) -> None:
        self._token = settings.supervisor_token
        self._enabled = bool(self._token)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    async def publish_sensor(
        self,
        entity_id: str,
        state: Any,
        attributes: dict[str, Any] | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not self._enabled:
            return
        payload = {"state": str(state), "attributes": attributes or {}}
        try:
            if client is not None:
                resp = await client.post(
                    f"{SUPERVISOR_CORE_API}/states/{entity_id}",
                    headers=self._headers(),
                    json=payload,
                )
                resp.raise_for_status()
            else:
                async with httpx.AsyncClient(timeout=10.0, trust_env=False) as local:
                    resp = await local.post(
                        f"{SUPERVISOR_CORE_API}/states/{entity_id}",
                        headers=self._headers(),
                        json=payload,
                    )
                    resp.raise_for_status()
        except Exception:
            logger.warning("Failed to publish HA sensor %s", entity_id, exc_info=True)

    async def publish_market_sensors(
        self,
        *,
        proven_trades_24h: int,
        proven_units_24h: int,
        realms_synced: int,
        total_realms: int,
        top_opportunity_count: int,
        top_headline: str | None = None,
        concentration_alerts: list[dict[str, Any]] | None = None,
    ) -> None:
        if not self._enabled:
            return
        alerts = concentration_alerts or []
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            await self.publish_sensor(
                "sensor.ha_wow_ah_concentration_alerts",
                len(alerts),
                {
                    "friendly_name": "WoW Alts Near Concentration Cap",
                    "icon": "mdi:flask-round-bottom-outline",
                    "state_class": "measurement",
                    "alerts": alerts,
                },
                client=client,
            )
            await self.publish_sensor(
                "sensor.ha_wow_ah_last_sync",
                datetime.now(UTC).isoformat(),
                {
                    "friendly_name": "WoW EU AH Last Sync",
                    "device_class": "timestamp",
                    "icon": "mdi:gold",
                },
                client=client,
            )
            await self.publish_sensor(
                "sensor.ha_wow_ah_proven_sales_24h",
                proven_trades_24h,
                {
                    "friendly_name": "WoW EU Proven Partial-Stack Sales (24h)",
                    "icon": "mdi:chart-bell-curve-cumulative",
                    "state_class": "measurement",
                    "proven_units_24h": proven_units_24h,
                },
                client=client,
            )
            await self.publish_sensor(
                "sensor.ha_wow_ah_realms_synced",
                realms_synced,
                {
                    "friendly_name": "WoW EU Connected Realms Synced",
                    "icon": "mdi:server-network",
                    "state_class": "measurement",
                    "total_realms": total_realms,
                },
                client=client,
            )
            await self.publish_sensor(
                "sensor.ha_wow_ah_top_opportunities",
                top_opportunity_count,
                {
                    "friendly_name": "WoW EU Casual Gold Opportunities",
                    "icon": "mdi:treasure-chest",
                    "state_class": "measurement",
                    "top_headline": top_headline or "None yet",
                },
                client=client,
            )
