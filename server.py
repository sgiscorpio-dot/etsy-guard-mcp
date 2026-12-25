"""Etsy Guard MCP Server — dual-transport (stdio + Streamable HTTP) entrypoint."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from typing import Any

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from auth import (
    MCPAuthRateLimitMiddleware,
    handle_creem_webhook_event,
    verify_creem_signature,
)
from db import init_db
from modules.margin import calc_etsy_true_margin, load_fee_rates
from modules.seo_audit import audit_seo_listing
from modules.trademark import check_trademark_risk

load_dotenv()

# Configure logging strictly to stderr (never stdout, which breaks stdio MCP transport)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("etsy_guard.server")

# Initialize SQLite tables on import/startup
init_db()

mcp = MCPServer(
    name="etsy-guard-mcp",
    title="Etsy Guard MCP",
    description=(
        "Pre-listing profit margin calculator, trademark risk checker, "
        "and SEO listing auditor for Etsy and Shopify sellers."
    ),
    version="0.1.0",
)


@mcp.tool(
    name="calc_etsy_true_margin",
    description=(
        "Calculate exact Etsy seller fees (listing, 6.5% transaction including shipping, "
        "tax-inclusive payment processing, June 2026 regulatory operating fee, and 12%/15% Offsite Ads), "
        "net profit, margin %, and breakeven price."
    ),
)
def tool_calc_etsy_true_margin(
    price: float,
    cost: float,
    shipping_cost: float = 0.0,
    shipping_charged: float = 0.0,
    market: str = "US",
    offsite_ads_tier: str = "none",
    estimated_tax_rate: float = 0.0,
) -> dict[str, Any]:
    """Calculate exact Etsy fees, net profit, profit margin, and breakeven selling price."""
    return calc_etsy_true_margin(
        price=price,
        cost=cost,
        shipping_cost=shipping_cost,
        shipping_charged=shipping_charged,
        market=market,
        offsite_ads_tier=offsite_ads_tier,
        estimated_tax_rate=estimated_tax_rate,
    )


@mcp.tool(
    name="check_trademark_risk",
    description=(
        "Check listing keywords against a curated high-risk Etsy trademark dictionary, "
        "30-day SQLite cache, and optional external USPTO/Marker API."
    ),
)
async def tool_check_trademark_risk(
    keywords: list[str],
    nice_class: str | None = None,
) -> dict[str, Any]:
    """Check keywords for trademark risks with mandatory legal disclaimer."""
    return await check_trademark_risk(keywords=keywords, nice_class=nice_class)


@mcp.tool(
    name="audit_seo_listing",
    description=(
        "Audit an Etsy listing title, 13 tags, and description for SEO health (0-100 score), "
        "front-40-character keyword stuffing, tag limits/duplicates, and high-risk trademark/policy words."
    ),
)
def tool_audit_seo_listing(
    title: str,
    tags: list[str],
    description: str = "",
) -> dict[str, Any]:
    """Audit listing SEO quality and scan for high-risk trademark or prohibited terms."""
    return audit_seo_listing(title=title, tags=tags, description=description)


@mcp.resource(
    "etsy://fee-structure/current",
    name="etsy_fee_structure_current",
    description="Current Etsy seller fee schedules for supported markets (US, UK, CA, EU).",
    mime_type="application/json",
)
def resource_fee_structure() -> str:
    """Return the current Etsy fee structure JSON."""
    return json.dumps(load_fee_rates(), indent=2, ensure_ascii=False)


def create_http_app() -> FastAPI:
    """Build the FastAPI ASGI application exposing Streamable HTTP MCP at /mcp."""
    mcp_http_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        init_db()
        async with mcp.session_manager.run():
            yield

    fastapi_app = FastAPI(
        title="Etsy Guard MCP",
        version="0.1.0",
        description="Remote Streamable HTTP MCP server for Etsy & Shopify sellers.",
        lifespan=lifespan,
    )

    fastapi_app.add_middleware(MCPAuthRateLimitMiddleware, protected_prefix="/mcp")

    @fastapi_app.get("/health")
    async def health_check() -> dict[str, str]:
        return {"status": "ok", "service": "etsy-guard-mcp"}

    @fastapi_app.post("/webhooks/creem")
    async def creem_webhook(request: Request) -> JSONResponse:
        webhook_secret = os.getenv("CREEM_WEBHOOK_SECRET", "").strip()
        if not webhook_secret:
            logger.error("CREEM_WEBHOOK_SECRET is not configured")
            return JSONResponse(
                status_code=503,
                content={"error": "Webhook secret not configured."},
            )

        raw_body = await request.body()
        signature = request.headers.get("creem-signature", "")
        if not verify_creem_signature(raw_body, signature, webhook_secret):
            logger.warning("Rejected Creem webhook with invalid signature")
            return JSONResponse(
                status_code=401,
                content={"error": "Invalid webhook signature."},
            )

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            return JSONResponse(
                status_code=400,
                content={"error": "Invalid JSON payload."},
            )

        result = handle_creem_webhook_event(payload)
        return JSONResponse(status_code=200, content=result)

    fastapi_app.mount("/", mcp_http_app)
    return fastapi_app


# ASGI entrypoint for `uvicorn server:app`
app = create_http_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Etsy Guard MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.getenv("MCP_TRANSPORT", "stdio"),
        help="Transport mode: 'stdio' (default) or 'streamable-http'.",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Shorthand for --transport streamable-http.",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("HOST", "0.0.0.0"),
        help="Bind host for HTTP mode (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("PORT", "8000")),
        help="Bind port for HTTP mode (default: 8000 or $PORT).",
    )
    args = parser.parse_args()

    transport = "streamable-http" if args.http else args.transport
    if transport == "streamable-http":
        logger.info("Starting etsy-guard-mcp in Streamable HTTP mode on %s:%d", args.host, args.port)
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            log_level=LOG_LEVEL.lower(),
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
    else:
        logger.info("Starting etsy-guard-mcp in stdio mode")
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
