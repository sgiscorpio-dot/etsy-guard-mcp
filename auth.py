"""Pluggable API key authentication, Creem webhook handling, and free-tier rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from db import (
    get_api_key_by_subscription,
    get_api_key_record,
    get_usage_count,
    increment_usage,
    init_db,
    set_subscription_keys_status,
    upsert_api_key,
)

logger = logging.getLogger("etsy_guard.auth")

DEFAULT_UPGRADE_URL = "https://www.creem.io/checkout/your-product"
DEV_TEST_KEY = "test-pro-key"
API_KEY_PREFIX = "eg_live_"

# Only charge free-tier quota on actual billable MCP operations
QUOTA_METHODS = {"tools/call", "resources/read"}

# Creem webhook event categories
CREEM_ACTIVATE_EVENTS = {"subscription.active", "checkout.completed"}
CREEM_DISABLE_EVENTS = {"subscription.canceled", "subscription.expired", "subscription.past_due"}


@dataclass
class AuthDecision:
    allowed: bool
    tier: str  # "pro" | "free"
    status_code: int = 200
    error_message: str = ""
    remaining_free_calls: int | None = None


class BaseKeyValidator(ABC):
    """Pluggable interface for validating Pro API keys (e.g. Creem/SQLite, Stripe, etc.)."""

    @abstractmethod
    async def validate_key(self, api_key: str, db_path: str | None = None) -> tuple[bool, str]:
        """Validate an API key and return (is_valid, reason_message)."""


class SQLiteCreemKeyValidator(BaseKeyValidator):
    """Default sub-millisecond validator backed by the local SQLite `api_keys` table."""

    async def validate_key(self, api_key: str, db_path: str | None = None) -> tuple[bool, str]:
        key = api_key.strip()
        if not key:
            return False, "Empty API key."

        dev_mode = os.getenv("DEV_MODE", "false").strip().lower() in {"1", "true", "yes"}
        if dev_mode and key == DEV_TEST_KEY:
            logger.info("DEV_MODE enabled: accepted test API key '%s'", DEV_TEST_KEY)
            return True, "Valid development API key."

        record = get_api_key_record(key, db_path=db_path)
        if record is None:
            return False, "Invalid API key."

        status = str(record.get("status", "")).strip().lower()
        if status == "active":
            return True, f"Valid {record.get('plan', 'pro')} API key."

        return False, f"API key is currently '{status}' (subscription inactive)."


_validator: BaseKeyValidator = SQLiteCreemKeyValidator()


def get_validator() -> BaseKeyValidator:
    """Return the active pluggable key validator."""
    return _validator


def set_validator(validator: BaseKeyValidator) -> None:
    """Swap the active key validator implementation (pluggable auth hook)."""
    global _validator
    _validator = validator


def generate_api_key(prefix: str = API_KEY_PREFIX) -> str:
    """Generate a cryptographically secure Etsy Guard API key with `eg_live_` prefix."""
    return f"{prefix}{secrets.token_hex(16)}"


def verify_creem_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    """Verify Creem webhook HMAC-SHA256 signature (`creem-signature` header)."""
    if not secret or not signature_header:
        return False

    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()

    expected = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected.lower(), provided.lower())


def _extract_creem_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize event fields from Creem webhook payloads."""
    event_type = str(payload.get("eventType") or payload.get("type") or "").strip().lower()
    obj = payload.get("object") or payload.get("data") or {}
    if not isinstance(obj, dict):
        obj = {}

    # Subscription ID: may live on object.subscription.id, object.subscription_id, or object.id
    subscription_obj = obj.get("subscription")
    if isinstance(subscription_obj, dict) and subscription_obj.get("id"):
        subscription_id = str(subscription_obj["id"])
    elif isinstance(subscription_obj, str) and subscription_obj:
        subscription_id = subscription_obj
    elif obj.get("subscription_id"):
        subscription_id = str(obj["subscription_id"])
    elif event_type.startswith("subscription.") and obj.get("id"):
        subscription_id = str(obj["id"])
    else:
        subscription_id = str(obj.get("id") or "")

    # Customer email
    customer_obj = obj.get("customer")
    if isinstance(customer_obj, dict) and customer_obj.get("email"):
        customer_email = str(customer_obj["email"])
    else:
        customer_email = str(obj.get("customer_email") or "")

    # Plan name / product identifier
    product_obj = obj.get("product")
    if isinstance(product_obj, dict):
        plan = str(product_obj.get("name") or product_obj.get("id") or "pro")
    else:
        plan = str(obj.get("plan") or "pro")

    # Optional Creem license key (if product has Creem license keys enabled)
    license_obj = obj.get("license")
    if isinstance(license_obj, dict) and license_obj.get("key"):
        creem_license_key = str(license_obj["key"]).strip()
    else:
        creem_license_key = str(obj.get("license_key") or "").strip()

    return {
        "event_type": event_type,
        "subscription_id": subscription_id,
        "customer_email": customer_email,
        "plan": plan,
        "creem_license_key": creem_license_key,
    }


def handle_creem_webhook_event(
    payload: dict[str, Any],
    db_path: str | None = None,
) -> dict[str, Any]:
    """Process a verified Creem webhook payload and update local `api_keys` table."""
    init_db(db_path)
    fields = _extract_creem_fields(payload)
    event_type = fields["event_type"]
    subscription_id = fields["subscription_id"]
    customer_email = fields["customer_email"]
    plan = fields["plan"]
    creem_license_key = fields["creem_license_key"]

    if event_type in CREEM_ACTIVATE_EVENTS:
        existing = (
            get_api_key_by_subscription(subscription_id, db_path=db_path)
            if subscription_id
            else None
        )
        if existing is not None:
            api_key = existing["api_key"]
        elif creem_license_key:
            api_key = creem_license_key
        else:
            api_key = generate_api_key()

        record = upsert_api_key(
            api_key=api_key,
            creem_subscription_id=subscription_id or None,
            customer_email=customer_email or None,
            plan=plan,
            status="active",
            db_path=db_path,
        )
        logger.info(
            "Creem event '%s': activated API key for subscription=%s email=%s",
            event_type,
            subscription_id,
            customer_email,
        )
        return {
            "status": "processed",
            "action": "activated",
            "event_type": event_type,
            "api_key": record["api_key"],
            "creem_subscription_id": record.get("creem_subscription_id"),
        }

    if event_type in CREEM_DISABLE_EVENTS:
        if not subscription_id:
            logger.warning("Creem disable event '%s' missing subscription_id", event_type)
            return {
                "status": "ignored",
                "action": "missing_subscription_id",
                "event_type": event_type,
            }

        updated = set_subscription_keys_status(
            creem_subscription_id=subscription_id,
            status="disabled",
            db_path=db_path,
        )
        logger.info(
            "Creem event '%s': disabled %d API key(s) for subscription=%s",
            event_type,
            updated,
            subscription_id,
        )
        return {
            "status": "processed",
            "action": "disabled",
            "event_type": event_type,
            "creem_subscription_id": subscription_id,
            "disabled_count": updated,
        }

    logger.debug("Ignoring unhandled Creem webhook event '%s'", event_type)
    return {
        "status": "ignored",
        "action": "unhandled_event",
        "event_type": event_type,
    }


def extract_api_key(request: Request) -> str:
    """Extract Bearer token from Authorization header or query parameter."""
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token

    for param in ("api_key", "key", "license_key"):
        val = request.query_params.get(param, "").strip()
        if val:
            return val

    return ""


def extract_client_id(request: Request) -> str:
    """Extract a stable client identifier for free-tier rate limiting."""
    client_header = request.headers.get("x-client-id", "").strip()
    if client_header:
        return f"client:{client_header}"

    forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    if forwarded_for:
        first_ip = forwarded_for.split(",")[0].strip()
        if first_ip:
            return f"ip:{first_ip}"

    client_host = request.client.host if request.client else "unknown"
    return f"ip:{client_host}"


async def authorize_request(
    request: Request,
    rpc_method: str | None = None,
    db_path: str | None = None,
) -> AuthDecision:
    """Authorize an incoming HTTP MCP request via Pro API key or Free daily quota."""
    init_db(db_path)
    upgrade_url = os.getenv("UPGRADE_URL", DEFAULT_UPGRADE_URL).strip()
    free_limit = int(os.getenv("FREE_DAILY_LIMIT", "3"))

    api_key = extract_api_key(request)
    if api_key:
        is_valid, message = await _validator.validate_key(api_key, db_path=db_path)
        if is_valid:
            return AuthDecision(allowed=True, tier="pro", status_code=200)
        return AuthDecision(
            allowed=False,
            tier="pro",
            status_code=401,
            error_message=(
                f"{message} Please verify your Etsy Guard API key or subscribe via Creem at: {upgrade_url}"
            ),
        )

    # Free user path
    client_id = extract_client_id(request)
    # Allow MCP protocol handshake/discovery methods without burning free tool calls
    if rpc_method is not None and rpc_method not in QUOTA_METHODS:
        used = get_usage_count(client_id, db_path=db_path)
        return AuthDecision(
            allowed=True,
            tier="free",
            status_code=200,
            remaining_free_calls=max(0, free_limit - used),
        )

    used = get_usage_count(client_id, db_path=db_path)
    if used >= free_limit:
        return AuthDecision(
            allowed=False,
            tier="free",
            status_code=429,
            error_message=(
                f"Free daily limit reached ({free_limit}/{free_limit} calls used today). "
                f"Upgrade to Etsy Guard Pro for unlimited checks: {upgrade_url}"
            ),
            remaining_free_calls=0,
        )

    new_count = increment_usage(client_id, db_path=db_path)
    return AuthDecision(
        allowed=True,
        tier="free",
        status_code=200,
        remaining_free_calls=max(0, free_limit - new_count),
    )


class MCPAuthRateLimitMiddleware(BaseHTTPMiddleware):
    """FastAPI/Starlette middleware protecting /mcp endpoints with Creem API key auth + free quota."""

    def __init__(self, app: Any, protected_prefix: str = "/mcp") -> None:
        super().__init__(app)
        self.protected_prefix = protected_prefix

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if not request.url.path.startswith(self.protected_prefix):
            return await call_next(request)

        # Allow CORS preflight requests
        if request.method == "OPTIONS":
            return await call_next(request)

        rpc_method: str | None = None
        rpc_id: Any = None
        if request.method == "POST":
            body = await request.body()
            if body:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        rpc_method = parsed.get("method")
                        rpc_id = parsed.get("id")
                except json.JSONDecodeError:
                    pass

        decision = await authorize_request(request, rpc_method=rpc_method)
        if not decision.allowed:
            return JSONResponse(
                status_code=decision.status_code,
                content={
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {
                        "code": -32001 if decision.status_code == 401 else -32029,
                        "message": decision.error_message,
                    },
                },
            )

        response = await call_next(request)
        response.headers["X-EtsyGuard-Tier"] = decision.tier
        if decision.remaining_free_calls is not None:
            response.headers["X-EtsyGuard-Remaining-Free-Calls"] = str(decision.remaining_free_calls)
        return response
