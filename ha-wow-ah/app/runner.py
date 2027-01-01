"""Dual-server asyncio entrypoint: Ingress UI (:8109), Agent REST+MCP (:8180), & Scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Generator

import uvicorn

from app.api.agent_rest import create_agent_app
from app.api.ingress_ui import create_ingress_app
from app.blizzard.client import BlizzardClient
from app.config import load_settings
from app.db.pool import DualRolePools
from app.db.repositories import IngestorRepository, MarketReadRepository
from app.ha.supervisor import HASupervisorClient
from app.ingestion.state_store import ActiveAuctionStateStore
from app.scheduler.runner import MarketSyncOrchestrator
from app.security.vault import (
    AgentTokenManager,
    BlizzardCredentialStore,
    CompanionTokenManager,
    SecretVault,
)


class _ManagedUvicornServer(uvicorn.Server):
    """Disable Uvicorn's global signal capture so runner.py owns clean SIGTERM/SIGINT shutdown."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


async def run_services() -> None:
    os.umask(0o077)
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logger = logging.getLogger("ha_wow_ah.runner")

    vault = SecretVault(settings.vault_dir)
    token_manager = AgentTokenManager(vault.scoped(AgentTokenManager.NAMESPACE))
    companion_token_manager = CompanionTokenManager(vault.scoped(CompanionTokenManager.NAMESPACE))
    cred_store = BlizzardCredentialStore(vault.scoped(BlizzardCredentialStore.NAMESPACE))
    state_store = ActiveAuctionStateStore(settings.state_dir / "active_auctions.sqlite")

    pools = DualRolePools(settings)
    await pools.open()

    ingestor_repo = IngestorRepository(pools)
    ingress_read_repo = MarketReadRepository(pools.ingestor_conn)
    agent_read_repo = MarketReadRepository(pools.agent_conn)

    blizzard = BlizzardClient(
        cred_store,
        region=settings.blizzard_region,
        locale=settings.blizzard_locale,
        max_concurrency=settings.realm_sync_concurrency,
    )
    ha_client = HASupervisorClient(settings)

    orchestrator = MarketSyncOrchestrator(
        settings=settings,
        blizzard=blizzard,
        ingestor_repo=ingestor_repo,
        read_repo=ingress_read_repo,
        state_store=state_store,
        ha_client=ha_client,
    )

    ingress_app = create_ingress_app(
        settings=settings,
        ingestor_repo=ingestor_repo,
        read_repo=ingress_read_repo,
        orchestrator=orchestrator,
        blizzard=blizzard,
        cred_store=cred_store,
        token_manager=token_manager,
        companion_token_manager=companion_token_manager,
    )
    agent_app = create_agent_app(
        read_repo=agent_read_repo,
        token_manager=token_manager,
        ingestor_repo=ingestor_repo,
        companion_token_manager=companion_token_manager,
    )

    ingress_server = _ManagedUvicornServer(
        uvicorn.Config(
            ingress_app,
            host=settings.ingress_host,
            port=settings.ingress_port,
            log_level=settings.log_level.lower(),
            proxy_headers=False,
            access_log=False,
            headers=[("Connection", "close")] if settings.dev_mode else None,
        )
    )
    agent_server = _ManagedUvicornServer(
        uvicorn.Config(
            agent_app,
            host=settings.agent_host,
            port=settings.agent_port,
            log_level=settings.log_level.lower(),
            proxy_headers=False,
            access_log=False,
        )
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    async def _shutdown_watcher() -> None:
        await stop_event.wait()
        ingress_server.should_exit = True
        agent_server.should_exit = True

    logger.info(
        "Starting ha-wow-ah (Ingress :%s, Agent REST+MCP :%s, Region: %s)",
        settings.ingress_port,
        settings.agent_port,
        settings.blizzard_region.upper(),
    )
    try:
        await asyncio.gather(
            ingress_server.serve(),
            agent_server.serve(),
            orchestrator.run_forever(stop_event),
            _shutdown_watcher(),
        )
    finally:
        await orchestrator.shutdown()
        await pools.close()


def main() -> None:
    asyncio.run(run_services())


if __name__ == "__main__":
    main()
