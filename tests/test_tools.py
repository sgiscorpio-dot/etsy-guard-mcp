"""Unit tests for Etsy Guard MCP core tools and database layer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from db import get_cached_trademark, init_db, set_cached_trademark
from modules.margin import calc_etsy_true_margin
from modules.seo_audit import audit_seo_listing
from modules.trademark import DISCLAIMER, check_trademark_risk
from server import resource_fee_structure


class TestMarginCalculator:
    def test_us_standard_margin_includes_shipping_in_fees(self) -> None:
        # Item $25 + Shipping charged $5 = $30 gross revenue
        # US fees:
        #   listing = $0.20
        #   transaction = 30 * 0.065 = $1.95
        #   payment = 30 * 0.03 + 0.25 = $1.15
        #   offsite = $0.00
        #   total_etsy_fees = 0.20 + 1.95 + 1.15 = $3.30
        # Seller costs: COGS $8 + shipping_cost $4 + fees $3.30 = $15.30
        # Net profit: 30 - 15.30 = $14.70 (49.0% margin)
        res = calc_etsy_true_margin(
            price=25.0,
            cost=8.0,
            shipping_cost=4.0,
            shipping_charged=5.0,
            market="US",
            offsite_ads_tier="none",
        )
        assert res["market"] == "US"
        assert res["currency"] == "USD"
        assert res["fees_breakdown"]["listing_fee"] == 0.20
        assert res["fees_breakdown"]["transaction_fee"] == 1.95
        assert res["fees_breakdown"]["payment_processing_fee"] == 1.15
        assert res["fees_breakdown"]["offsite_ads_fee"] == 0.0
        assert res["fees_breakdown"]["total_etsy_fees"] == 3.30
        assert res["profitability"]["net_profit"] == 14.70
        assert res["profitability"]["profit_margin_pct"] == 49.0

    def test_offsite_ads_15_percent_and_breakeven(self) -> None:
        res = calc_etsy_true_margin(
            price=20.0,
            cost=12.0,
            shipping_cost=5.0,
            shipping_charged=0.0,
            market="US",
            offsite_ads_tier="15%",
        )
        # Gross $20, offsite ads = $3.00, transaction = $1.30, payment = $0.85, listing = $0.20 -> total fees $5.35
        assert res["fees_breakdown"]["offsite_ads_fee"] == 3.00
        assert res["fees_breakdown"]["total_etsy_fees"] == 5.35
        assert res["profitability"]["net_profit"] == -2.35
        assert len(res["warnings"]) == 1
        # Verify breakeven price yields ~0 net profit
        be_price = res["profitability"]["breakeven_price"]
        be_check = calc_etsy_true_margin(
            price=be_price,
            cost=12.0,
            shipping_cost=5.0,
            shipping_charged=0.0,
            market="US",
            offsite_ads_tier="15%",
        )
        assert abs(be_check["profitability"]["net_profit"]) <= 0.02

    def test_uk_market_includes_2026_regulatory_fee(self) -> None:
        res = calc_etsy_true_margin(
            price=50.0,
            cost=15.0,
            shipping_cost=4.0,
            shipping_charged=5.0,
            market="UK",
            offsite_ads_tier="12%",
        )
        assert res["currency"] == "GBP"
        assert res["fees_breakdown"]["regulatory_operating_fee"] == round(55.0 * 0.0048, 2)
        assert res["fees_breakdown"]["offsite_ads_fee"] == round(55.0 * 0.12, 2)

    @pytest.mark.parametrize(
        ("market", "expected_rate"),
        [
            ("US", 0.0),
            ("UK", 0.0048),
            ("FR", 0.0114),
            ("France", 0.0114),
            ("IT", 0.0080),
            ("ES", 0.0088),
            ("CA", 0.0050),
            ("HU", 0.0197),
            ("VN", 0.0124),
            ("IN", 0.0005),
            ("TR", 0.0167),
            ("Türkiye", 0.0167),
        ],
    )
    def test_june_2026_regulatory_operating_fee_rates(self, market: str, expected_rate: float) -> None:
        res = calc_etsy_true_margin(price=100.0, cost=20.0, market=market)
        assert res["fees_breakdown"]["regulatory_operating_fee"] == round(100.0 * expected_rate, 2)

    def test_estimated_tax_rate_applies_only_to_payment_processing(self) -> None:
        # Gross pre-tax = $100, 10% tax -> $110 tax-inclusive total
        # UK: transaction = 100 * 0.065 = 6.50 (pre-tax)
        #     regulatory = 100 * 0.0048 = 0.48 (pre-tax)
        #     payment = 110 * 0.04 + 0.20 = 4.60 (tax-inclusive!)
        res = calc_etsy_true_margin(
            price=100.0,
            cost=20.0,
            market="UK",
            estimated_tax_rate=0.10,
        )
        assert res["inputs"]["estimated_tax_rate"] == 0.10
        assert res["inputs"]["estimated_tax_amount"] == 10.00
        assert res["inputs"]["tax_inclusive_total"] == 110.00
        assert res["fees_breakdown"]["transaction_fee"] == 6.50
        assert res["fees_breakdown"]["regulatory_operating_fee"] == 0.48
        assert res["fees_breakdown"]["payment_processing_fee"] == 4.60

        # Verify breakeven price still yields ~0 net profit with tax rate enabled
        be_price = res["profitability"]["breakeven_price"]
        be_check = calc_etsy_true_margin(
            price=be_price,
            cost=20.0,
            market="UK",
            estimated_tax_rate=0.10,
        )
        assert abs(be_check["profitability"]["net_profit"]) <= 0.02

    def test_invalid_market_raises(self) -> None:
        with pytest.raises(ValueError, match="Unsupported market"):
            calc_etsy_true_margin(price=10.0, cost=2.0, market="JP")


class TestTrademarkChecker:
    @pytest.mark.asyncio
    async def test_private_risk_word_hit_and_unverified_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TRADEMARK_API_KEY", raising=False)
        monkeypatch.delenv("TRADEMARK_API_URL", raising=False)
        db_file = tmp_path / "test.db"

        res = await check_trademark_risk(
            keywords=["baby onesie", "handmade linen romper"],
            nice_class="25",
            db_path=db_file,
        )
        assert res["overall_risk"] == "HIGH"
        assert res["high_risk_count"] == 1
        assert res["checked_count"] == 2
        assert res["disclaimer"] == DISCLAIMER

        first, second = res["results"]
        assert first["source"] == "private_risk_dictionary"
        assert first["matched_term"] == "onesie"
        assert "bodysuit" in first["safe_alternative"].lower()

        assert second["source"] == "local_fallback_unverified"
        assert second["risk_level"] == "UNVERIFIED"
        assert second["note"] == "Not in local high-risk dictionary; external USPTO API not configured."
        assert second["external_api_configured"] is False

        # When only non-dictionary keywords are queried without API key, overall_risk must be UNVERIFIED
        unverified_only = await check_trademark_risk(
            keywords=["handmade linen romper"],
            nice_class="25",
            db_path=db_file,
        )
        assert unverified_only["overall_risk"] == "UNVERIFIED"

    @pytest.mark.asyncio
    async def test_sqlite_cache_hit(self, tmp_path: Path) -> None:
        db_file = tmp_path / "cache_test.db"
        init_db(db_file)
        cached_payload = {
            "keyword": "custom widget",
            "risk_level": "MEDIUM",
            "matched_term": "WIDGET",
            "class_code": "028",
            "note": "Cached external lookup",
            "safe_alternative": "custom gadget",
            "source": "external_trademark_api",
        }
        set_cached_trademark("custom widget::028", cached_payload, db_path=db_file)

        assert get_cached_trademark("custom widget::028", db_path=db_file) is not None

        res = await check_trademark_risk(
            keywords=["custom widget"],
            nice_class="28",
            db_path=db_file,
        )
        assert res["overall_risk"] == "MEDIUM"
        assert res["results"][0]["from_cache"] is True
        assert res["results"][0]["note"] == "Cached external lookup"
        assert res["disclaimer"] == DISCLAIMER

    @pytest.mark.asyncio
    async def test_goalieip_post_adapter_parses_data_and_caches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        monkeypatch.setenv("TRADEMARK_API_KEY", "gip_test_123")
        monkeypatch.setenv("TRADEMARK_API_URL", "https://www.goalieip.com/api/v1/trademarks/search")
        db_file = tmp_path / "goalie.db"
        captured: dict = {}

        class FakeResp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {
                    "data": [
                        {
                            "serialNumber": "97123456",
                            "registrationNumber": "6789012",
                            "markLiteral": "PATAGONIA",
                            "ownerName": "Patagonia, Inc.",
                            "currentStatusCode": "700",
                            "internationalClasses": ["025"],
                        }
                    ],
                    "meta": {"total": 12, "page": 1, "pageSize": 10},
                }

        async def fake_post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return FakeResp()

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        res = await check_trademark_risk(
            keywords=["patagonia"],
            nice_class="25",
            db_path=db_file,
        )
        assert captured["url"] == "https://www.goalieip.com/api/v1/trademarks/search"
        assert captured["json"]["markLiteral"] == "patagonia"
        assert captured["json"]["internationalClasses"] == ["025"]
        assert captured["headers"]["Authorization"] == "Bearer gip_test_123"
        assert res["overall_risk"] == "HIGH"
        item = res["results"][0]
        assert item["external_api_configured"] is True
        assert item["source"] == "external_trademark_api"
        assert item["owner"] == "Patagonia, Inc."
        assert item["total_matches"] == 12

    @pytest.mark.asyncio
    async def test_goalieip_ranking_prefers_exact_active_class_match(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        monkeypatch.setenv("TRADEMARK_API_KEY", "gip_test_123")
        monkeypatch.setenv("TRADEMARK_API_URL", "https://www.goalieip.com/api/v1/trademarks/search")
        db_file = tmp_path / "goalie_rank.db"

        class FakeResp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {
                    "data": [
                        {
                            "serialNumber": "99029710",
                            "registrationNumber": "0000000",
                            "markLiteral": "PATAGONIA GUY",
                            "ownerName": "PATAGONIA GUY LLC",
                            "currentStatusCode": "601",
                            "internationalClasses": ["025"],
                        },
                        {
                            "serialNumber": "73000001",
                            "registrationNumber": "1111111",
                            "markLiteral": "PATAGONIA",
                            "ownerName": "Old Dead Co",
                            "currentStatusCode": "602",
                            "internationalClasses": ["025"],
                        },
                        {
                            "serialNumber": "74000002",
                            "registrationNumber": "2222222",
                            "markLiteral": "PATAGONIA",
                            "ownerName": "Patagonia Wine Co",
                            "currentStatusCode": "800",
                            "internationalClasses": ["033"],
                        },
                        {
                            "serialNumber": "75000003",
                            "registrationNumber": "1234567",
                            "markLiteral": " PATAGONIA ",
                            "ownerName": "Patagonia, Inc.",
                            "currentStatusCode": "800",
                            "internationalClasses": ["025"],
                        },
                    ],
                    "meta": {"total": 4, "page": 1, "pageSize": 25},
                }

        async def fake_post(self, url, json=None, headers=None):
            return FakeResp()

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

        res = await check_trademark_risk(
            keywords=["patagonia"],
            nice_class="025",
            db_path=db_file,
        )
        top = res["results"][0]
        assert top["matched_term"] == "PATAGONIA"
        assert top["owner"] == "Patagonia, Inc."
        assert top["status_code"] == "800"
        assert top["class_code"] == "025"
        assert top["risk_level"] == "HIGH"


class TestSeoAuditor:
    def test_clean_listing_high_score(self) -> None:
        title = "Organic Linen Baby Bodysuit, Personalized Newborn Gift, Soft Cotton Infant Romper for Shower"
        tags = [
            "linen baby bodysuit",
            "newborn gift",
            "infant romper",
            "baby shower gift",
            "organic baby clothes",
            "custom baby outfit",
            "minimalist baby",
            "gender neutral baby",
            "coming home outfit",
            "soft cotton romper",
            "handmade baby gift",
            "toddler bodysuit",
            "new mom gift",
        ]
        res = audit_seo_listing(
            title=title,
            tags=tags,
            description="Soft handmade organic linen baby bodysuit sewn with care.",
        )
        assert res["health_score"] >= 90
        assert res["grade"] == "A"
        assert res["trademark_hits"] == []
        assert res["prohibited_hits"] == []

    def test_problematic_listing_flags_risks_and_tags(self) -> None:
        title = "Baby Baby Onesie Gift with Velcro Strap - Inspired by Famous Brand"
        tags = [
            "onesie",
            "onesie",
            "this tag is way longer than twenty characters",
            "",
        ]
        res = audit_seo_listing(
            title=title,
            tags=tags,
            description="Great replica style baby gift.",
        )
        assert res["health_score"] < 50
        assert len(res["trademark_hits"]) >= 2
        assert len(res["prohibited_hits"]) >= 1
        assert "onesie" in res["tags_analysis"]["duplicate_tags"]
        assert len(res["tags_analysis"]["overlong_tags"]) == 1


def test_fee_structure_resource_returns_valid_json() -> None:
    raw = resource_fee_structure()
    parsed = json.loads(raw)
    assert set(parsed["markets"].keys()) >= {"US", "UK", "CA", "EU"}


@pytest.mark.asyncio
async def test_risk_words_50_entries_and_extreme_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from modules.trademark import load_risk_words

    monkeypatch.delenv("TRADEMARK_API_KEY", raising=False)
    words = load_risk_words()
    assert len(words) == 50

    res = await check_trademark_risk(
        keywords=["louis vuitton bag", "crocs charms", "starbucks cold cup wrap"],
        db_path=tmp_path / "extreme.db",
    )
    assert res["overall_risk"] == "EXTREME"
    assert res["high_risk_count"] == 3
    assert [r["matched_term"] for r in res["results"]] == ["louis vuitton", "crocs", "starbucks"]

