"""GridMind FastAPI application entry point.
Starts APScheduler on startup, mounts all routers, exposes WebSocket endpoint."""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from app.auth import auth_enabled, require_api_key
from app.config import settings
from app.core.scheduler import scheduler
from app.routers import optimization, immersion, overrides, history, system, dev, agent
from app.websocket.manager import manager

logging.basicConfig(level=settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("GridMind starting up")
    if auth_enabled():
        logger.info("API authentication is ON (API_KEY set)")
    else:
        logger.warning("API authentication is OFF: anyone who can reach this port can control GridMind. Set API_KEY to enable it.")
        if settings.api_key_readonly:
            logger.warning("API_KEY_READONLY has no effect while API_KEY is empty: the API is fully open.")
    scheduler.start()
    yield
    logger.info("GridMind shutting down")
    scheduler.shutdown(wait=False)


app = FastAPI(
    title="GridMind API",
    version="1.0.0",
    description="Solar battery intelligence system",
    lifespan=lifespan,
)

# Parse CORS origins from config (comma-separated string).
# Set CORS_ORIGINS env var to restrict to specific frontend URL in production.
# Example: CORS_ORIGINS=http://192.168.1.76:3009
_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount routers. Every /api/v1 route requires the API key when API_KEY is set.
_protected = [Depends(require_api_key)]
for _router in (optimization, immersion, overrides, history, system, dev, agent):
    app.include_router(_router.router, prefix="/api/v1", dependencies=_protected)


@app.get("/api/v1/auth/check", dependencies=_protected, tags=["auth"])
async def auth_check():
    """Used by the web UI to validate the saved password. 200 = OK, 401 = wrong/missing."""
    return {"ok": True, "auth_enabled": auth_enabled()}


@app.get("/health")
async def health():
    return {"status": "ok", "scheduler_running": scheduler.running}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.handle(websocket)
