from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.auth import scoped
from app.routers import (
    admin,
    config,
    counselor_enrollment,
    disbursements,
    donations,
    groups,
    health,
    messaging,
    orgs,
    wallets,
    whoami,
)
from app.settings import get_settings


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        background = None
        if settings.run_worker_in_api:
            from app import worker

            background = worker.start_in_background()
        try:
            yield
        finally:
            if background:
                thread, stop = background
                stop.set()
                thread.join(timeout=10)

    app = FastAPI(title="Resilience API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
        allow_credentials=False,  # no cookies anywhere
    )
    app.include_router(health.router)
    app.include_router(config.router)
    app.include_router(whoami.router)
    app.include_router(scoped.router)
    app.include_router(orgs.router)
    app.include_router(counselor_enrollment.router)
    app.include_router(groups.router)
    app.include_router(groups.member_router)
    app.include_router(messaging.router)
    app.include_router(disbursements.router)
    app.include_router(donations.router)
    app.include_router(wallets.router)
    app.include_router(admin.router)
    if settings.app_env == "test":
        from app.routers import mock_payments

        app.include_router(mock_payments.router)
    return app


app = create_app()
