"""Tests for HTTP Streamable MCP endpoint, Creem webhook auth, and free-tier rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from db import get_api_key_record
from server import create_http_app


def _mcp_tool_call_payload(req_id: int = 1) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {
            "name": "calc_etsy_true_margin",
            "arguments": {
                "price": 25.0,
                "cost": 8.0,
                "shipping_cost": 4.0,
                "shipping_charged": 5.0,
                "market": "US",
                "offsite_ads_tier": "none",
            },
        },
    }


def _sign_creem_payload(payload: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig


def test_health_endpoint() -> None:
    app = create_http_app()
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


def test_free_tier_rate_limit_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "rate_limit.db"))
    monkeypatch.setenv("FREE_DAILY_LIMIT", "3")
    monkeypatch.setenv("UPGRADE_URL", "https://www.creem.io/checkout/etsy-guard")

    app = create_http_app()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "X-Forwarded-For": "203.0.113.42",
    }

    with TestClient(app) as client:
        for i in range(1, 4):
            resp = client.post("/mcp", json=_mcp_tool_call_payload(i), headers=headers)
            assert resp.status_code == 200, resp.text
            assert resp.headers.get("X-EtsyGuard-Tier") == "free"
            assert resp.headers.get("X-EtsyGuard-Remaining-Free-Calls") == str(3 - i)

        blocked = client.post("/mcp", json=_mcp_tool_call_payload(4), headers=headers)
        assert blocked.status_code == 429
        body = blocked.json()
        assert "Free daily limit reached" in body["error"]["message"]
        assert "https://www.creem.io/checkout/etsy-guard" in body["error"]["message"]


def test_dev_mode_pro_key_bypasses_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "pro_key.db"))
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setenv("FREE_DAILY_LIMIT", "1")

    app = create_http_app()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": "Bearer test-pro-key",
    }

    with TestClient(app) as client:
        for i in range(1, 5):
            resp = client.post("/mcp", json=_mcp_tool_call_payload(i), headers=headers)
            assert resp.status_code == 200, resp.text
            assert resp.headers.get("X-EtsyGuard-Tier") == "pro"


def test_query_param_pro_key_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "query_key.db"))
    monkeypatch.setenv("DEV_MODE", "true")

    app = create_http_app()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app) as client:
        resp = client.post("/mcp?api_key=test-pro-key", json=_mcp_tool_call_payload(1), headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("X-EtsyGuard-Tier") == "pro"


def test_invalid_api_key_returns_401(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "invalid_key.db"))
    monkeypatch.setenv("DEV_MODE", "false")

    app = create_http_app()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": "Bearer eg_live_nonexistent_key",
    }

    with TestClient(app) as client:
        resp = client.post("/mcp", json=_mcp_tool_call_payload(1), headers=headers)
        assert resp.status_code == 401
        assert "Invalid API key" in resp.json()["error"]["message"]


def test_creem_webhook_rejects_invalid_signature(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "creem_sig.db"))
    monkeypatch.setenv("CREEM_WEBHOOK_SECRET", "whsec_test_secret_123")

    app = create_http_app()
    payload = {"eventType": "subscription.active", "object": {"id": "sub_001"}}

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/creem",
            content=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "creem-signature": "bad_sig"},
        )
        assert resp.status_code == 401


def test_creem_webhook_lifecycle_activate_and_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "creem_lifecycle.db"
    secret = "whsec_creem_super_secret"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("CREEM_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("DEV_MODE", "false")

    app = create_http_app()
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app) as client:
        # 1. subscription.active -> auto-generates eg_live_ API key
        activate_payload = {
            "eventType": "subscription.active",
            "object": {
                "id": "sub_creem_1001",
                "customer": {"email": "seller@example.com"},
                "product": {"name": "Etsy Guard Pro Monthly"},
            },
        }
        raw_act, sig_act = _sign_creem_payload(activate_payload, secret)
        wh_resp = client.post(
            "/webhooks/creem",
            content=raw_act,
            headers={"Content-Type": "application/json", "creem-signature": sig_act},
        )
        assert wh_resp.status_code == 200, wh_resp.text
        wh_data = wh_resp.json()
        assert wh_data["action"] == "activated"
        api_key = wh_data["api_key"]
        assert api_key.startswith("eg_live_")

        record = get_api_key_record(api_key, db_path=db_file)
        assert record is not None
        assert record["status"] == "active"
        assert record["customer_email"] == "seller@example.com"
        assert record["creem_subscription_id"] == "sub_creem_1001"

        # 2. Generated key authenticates /mcp immediately as Pro
        ok_resp = client.post(
            "/mcp",
            json=_mcp_tool_call_payload(1),
            headers={**mcp_headers, "Authorization": f"Bearer {api_key}"},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.headers.get("X-EtsyGuard-Tier") == "pro"

        # 3. subscription.canceled -> disables the key
        cancel_payload = {
            "eventType": "subscription.canceled",
            "object": {"id": "sub_creem_1001"},
        }
        raw_can, sig_can = _sign_creem_payload(cancel_payload, secret)
        cancel_resp = client.post(
            "/webhooks/creem",
            content=raw_can,
            headers={"Content-Type": "application/json", "creem-signature": sig_can},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["action"] == "disabled"
        assert cancel_resp.json()["disabled_count"] == 1

        # 4. Disabled key is now rejected with 401
        denied = client.post(
            "/mcp",
            json=_mcp_tool_call_payload(2),
            headers={**mcp_headers, "Authorization": f"Bearer {api_key}"},
        )
        assert denied.status_code == 401
        assert "disabled" in denied.json()["error"]["message"]


def test_creem_checkout_completed_records_creem_license_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "creem_license.db"
    secret = "whsec_creem_license_secret"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("CREEM_WEBHOOK_SECRET", secret)

    app = create_http_app()
    payload = {
        "eventType": "checkout.completed",
        "object": {
            "id": "ch_999",
            "subscription": {"id": "sub_creem_2002"},
            "customer": {"email": "pro@shop.com"},
            "product": {"name": "Etsy Guard Pro"},
            "license": {"key": "CREEM-LIC-XYZ-999"},
        },
    }
    raw, sig = _sign_creem_payload(payload, secret)

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/creem",
            content=raw,
            headers={"Content-Type": "application/json", "creem-signature": sig},
        )
        assert resp.status_code == 200
        assert resp.json()["api_key"] == "CREEM-LIC-XYZ-999"

        # Immediately usable as Bearer token on /mcp
        mcp_resp = client.post(
            "/mcp",
            json=_mcp_tool_call_payload(1),
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer CREEM-LIC-XYZ-999",
            },
        )
        assert mcp_resp.status_code == 200
        assert mcp_resp.headers.get("X-EtsyGuard-Tier") == "pro"
