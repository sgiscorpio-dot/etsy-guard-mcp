"""Etsy true profit margin calculator module."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("etsy_guard.margin")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FEE_RATES_PATH = DATA_DIR / "fee_rates.json"

MARKET_ALIASES: dict[str, str] = {
    "UNITED STATES": "US",
    "USA": "US",
    "UNITED KINGDOM": "UK",
    "GB": "UK",
    "CANADA": "CA",
    "FRANCE": "FR",
    "ITALY": "IT",
    "SPAIN": "ES",
    "HUNGARY": "HU",
    "VIETNAM": "VN",
    "INDIA": "IN",
    "TURKEY": "TR",
    "TÜRKIYE": "TR",
    "TURKIYE": "TR",
}


def load_fee_rates(path: Path | None = None) -> dict[str, Any]:
    """Load Etsy fee schedule dictionary from JSON."""
    target = path or FEE_RATES_PATH
    with target.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _normalize_offsite_tier(offsite_ads_tier: str) -> str:
    """Normalize offsite ads tier input to 'none', '12%', or '15%'."""
    raw = (offsite_ads_tier or "none").strip().lower()
    if raw in {"none", "0", "0%", "off", "false"}:
        return "none"
    if raw in {"12", "12%", "0.12", "high_volume"}:
        return "12%"
    if raw in {"15", "15%", "0.15", "standard"}:
        return "15%"
    raise ValueError(
        f"Unsupported offsite_ads_tier '{offsite_ads_tier}'. "
        "Must be one of: 'none', '12%', '15%'."
    )


def _normalize_market(market: str) -> str:
    """Normalize market code or country name to canonical market key."""
    key = (market or "US").strip().upper()
    return MARKET_ALIASES.get(key, key)


def calc_etsy_true_margin(
    price: float,
    cost: float,
    shipping_cost: float = 0.0,
    shipping_charged: float = 0.0,
    market: str = "US",
    offsite_ads_tier: str = "none",
    estimated_tax_rate: float = 0.0,
) -> dict[str, Any]:
    """Calculate exact Etsy fees, net profit, margin, and breakeven selling price.

    Args:
        price: Item listing price charged to buyer (excluding shipping).
        cost: Unit cost of goods sold (COGS: materials, packaging, labor).
        shipping_cost: Actual shipping label / fulfillment cost paid by seller.
        shipping_charged: Shipping fee paid by buyer (0.0 for free shipping).
        market: Etsy seller market code or country name (US, UK, CA, EU, FR, IT, ES, HU, VN, IN, TR).
        offsite_ads_tier: Offsite Ads attribution tier ('none', '12%', '15%').
        estimated_tax_rate: Optional sales tax / VAT rate as a decimal (e.g. 0.08 for 8%).
            Per Etsy rules, payment processing fee is calculated on the tax-inclusive total,
            while transaction fee and regulatory operating fee remain pre-tax.

    Returns:
        Structured dictionary with fee breakdown, profit metrics, and breakeven price.
    """
    if price < 0 or cost < 0 or shipping_cost < 0 or shipping_charged < 0:
        raise ValueError("price, cost, shipping_cost, and shipping_charged must be non-negative.")
    if estimated_tax_rate < 0 or estimated_tax_rate >= 1.0:
        raise ValueError("estimated_tax_rate must be between 0.0 and < 1.0 (e.g. 0.08 for 8%).")

    fee_data = load_fee_rates()
    market_key = _normalize_market(market)
    markets = fee_data.get("markets", {})
    if market_key not in markets:
        supported = ", ".join(sorted(markets.keys()))
        raise ValueError(f"Unsupported market '{market}'. Supported markets: {supported}.")

    tier_key = _normalize_offsite_tier(offsite_ads_tier)
    offsite_rate = float(fee_data["offsite_ads_tiers"][tier_key])
    offsite_cap = float(fee_data.get("offsite_ads_cap_usd", 100.0))

    cfg = markets[market_key]
    currency = cfg["currency"]

    gross_revenue = price + shipping_charged
    estimated_tax_amount = gross_revenue * estimated_tax_rate
    tax_inclusive_total = gross_revenue + estimated_tax_amount

    listing_fee = float(cfg["listing_fee_usd"])
    transaction_rate = float(cfg["transaction_fee_rate"])
    payment_rate = float(cfg["payment_processing_fee_rate"])
    payment_fixed = float(cfg["payment_processing_fixed_fee"])
    regulatory_rate = float(cfg.get("regulatory_operating_fee_rate", 0.0))

    # Per Etsy official rules:
    # - Transaction, Regulatory Operating, and Offsite Ads fees apply to pre-tax (item + shipping).
    # - Payment Processing fee applies to the tax-inclusive order total (item + shipping + tax/VAT).
    transaction_fee = gross_revenue * transaction_rate
    payment_processing_fee = (tax_inclusive_total * payment_rate) + payment_fixed
    regulatory_operating_fee = gross_revenue * regulatory_rate
    offsite_ads_fee = min(gross_revenue * offsite_rate, offsite_cap)

    total_etsy_fees = (
        listing_fee
        + transaction_fee
        + payment_processing_fee
        + regulatory_operating_fee
        + offsite_ads_fee
    )
    total_seller_costs = cost + shipping_cost + total_etsy_fees
    net_profit = gross_revenue - total_seller_costs
    profit_margin_pct = (net_profit / gross_revenue * 100.0) if gross_revenue > 0 else 0.0
    roi_pct = (net_profit / (cost + shipping_cost) * 100.0) if (cost + shipping_cost) > 0 else 0.0

    # Breakeven item price accounting for payment processing fee on tax-inclusive total
    effective_payment_rate = payment_rate * (1.0 + estimated_tax_rate)
    variable_rate_sum = transaction_rate + effective_payment_rate + regulatory_rate + offsite_rate
    fixed_costs = cost + shipping_cost + listing_fee + payment_fixed
    if variable_rate_sum < 1.0:
        breakeven_gross = fixed_costs / (1.0 - variable_rate_sum)
        if offsite_rate > 0 and breakeven_gross * offsite_rate > offsite_cap:
            non_offsite_rate = transaction_rate + effective_payment_rate + regulatory_rate
            breakeven_gross = (fixed_costs + offsite_cap) / (1.0 - non_offsite_rate)
        breakeven_price = max(0.0, breakeven_gross - shipping_charged)
    else:
        breakeven_price = 0.0

    warnings: list[str] = []
    if net_profit < 0:
        warnings.append(
            f"Unprofitable listing: you lose {abs(net_profit):.2f} {currency} per order. "
            f"Raise item price to at least {breakeven_price:.2f} {currency} to break even."
        )
    elif profit_margin_pct < 15.0:
        warnings.append(
            f"Thin margin ({profit_margin_pct:.1f}%). Consider raising price or reducing COGS/shipping "
            "to survive Etsy Offsite Ads or discount promotions."
        )

    logger.debug(
        "Calculated margin for market=%s price=%.2f gross=%.2f tax_rate=%.4f net=%.2f",
        market_key,
        price,
        gross_revenue,
        estimated_tax_rate,
        net_profit,
    )

    return {
        "market": market_key,
        "currency": currency,
        "offsite_ads_tier": tier_key,
        "inputs": {
            "price": round(price, 2),
            "cost": round(cost, 2),
            "shipping_cost": round(shipping_cost, 2),
            "shipping_charged": round(shipping_charged, 2),
            "gross_revenue": round(gross_revenue, 2),
            "estimated_tax_rate": estimated_tax_rate,
            "estimated_tax_amount": round(estimated_tax_amount, 2),
            "tax_inclusive_total": round(tax_inclusive_total, 2),
        },
        "fees_breakdown": {
            "listing_fee": round(listing_fee, 2),
            "transaction_fee": round(transaction_fee, 2),
            "payment_processing_fee": round(payment_processing_fee, 2),
            "regulatory_operating_fee": round(regulatory_operating_fee, 2),
            "offsite_ads_fee": round(offsite_ads_fee, 2),
            "total_etsy_fees": round(total_etsy_fees, 2),
            "effective_etsy_fee_rate_pct": round(
                (total_etsy_fees / gross_revenue * 100.0) if gross_revenue > 0 else 0.0, 2
            ),
        },
        "profitability": {
            "total_seller_costs": round(total_seller_costs, 2),
            "net_profit": round(net_profit, 2),
            "profit_margin_pct": round(profit_margin_pct, 2),
            "roi_pct": round(roi_pct, 2),
            "breakeven_price": round(breakeven_price, 2),
        },
        "warnings": warnings,
    }
