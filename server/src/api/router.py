"""REST API routers.

/api/v1/*       -- Free and auth-gated endpoints
/api/v1/agent/* -- mangrove-agent endpoints (free discovery + auth-gated actions)
/api/x402/*     -- x402 payment-gated endpoints
"""
from fastapi import APIRouter

from src.api.routes.brokers import router as brokers_router
from src.api.routes.cex import router as cex_router
from src.api.routes.dex import router as dex_router
from src.api.routes.discovery import router as discovery_router
from src.api.routes.hello_mangrove import router as hello_mangrove_router
from src.api.routes.logs import router as logs_router
from src.api.routes.marketplace import router as marketplace_router
from src.api.routes.oauth import router as oauth_router
from src.api.routes.portfolio import router as portfolio_router
from src.api.routes.reference_strategies import router as reference_strategies_router
from src.api.routes.strategies import router as strategies_router
from src.api.routes.wallet import router as wallet_router
from src.api.routes.x402_channels import router as x402_channels_router
from src.api.routes.x402_spend import router as x402_spend_router

# Free + auth-gated
api_router = APIRouter(prefix="/api/v1")

# mangrove-agent namespace
agent_router = APIRouter(prefix="/agent")
agent_router.include_router(oauth_router)
agent_router.include_router(discovery_router, tags=["discovery"])
agent_router.include_router(wallet_router)
agent_router.include_router(cex_router)
agent_router.include_router(brokers_router)
agent_router.include_router(dex_router)
agent_router.include_router(marketplace_router)
agent_router.include_router(strategies_router)
agent_router.include_router(portfolio_router)
agent_router.include_router(x402_spend_router)
agent_router.include_router(x402_channels_router)
agent_router.include_router(reference_strategies_router)
agent_router.include_router(logs_router)

api_router.include_router(agent_router)

# x402 payment-gated (hello_mangrove is the smoke test for the payment path)
x402_router = APIRouter(prefix="/api/x402")
x402_router.include_router(hello_mangrove_router, tags=["x402"])
