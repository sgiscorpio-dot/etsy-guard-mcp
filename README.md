# Etsy Guard MCP

**Pre-listing profit margin calculator, trademark risk scanner, and SEO auditor for Etsy & Shopify sellers — built for Claude Desktop, Cursor, and AI agents via the Model Context Protocol (MCP).**

Stop losing money to hidden Etsy fees (like 6.5% transaction fees on shipping and 12%/15% Offsite Ads) and avoid sudden shop suspensions from trademarked "genericized" terms like *Onesie*, *Velcro*, or *Popsicle*.

---

## Why Etsy Guard MCP?

- **True Net Profit Math**: Accounts for Etsy's `$0.20` listing fee, `6.5%` transaction fee *including buyer-paid shipping*, market-specific payment processing + regulatory fees (`US`, `UK`, `CA`, `EU`), and `12%` / `15%` Offsite Ads fees (with the `$100` cap) — plus exact breakeven price.
- **Instant Trademark Risk Screening**: Checks keywords against a curated high-risk Etsy trademark dictionary and a 30-day SQLite cache before hitting external USPTO/Marker APIs, cutting third-party API costs by up to 80%.
- **Actionable SEO & Policy Audit**: Scores listings from `0–100` across title length, first-40-character keyword stuffing, all 13 tags (20-char limit, duplicates, single-word waste), trademark traps, and prohibited policy claims.
- **Dual Transport & Creem Monetization Ready**: Runs locally over `stdio` or remotely over **Streamable HTTP** (`/mcp`) with pluggable sub-millisecond API key auth backed by **Creem (`creem.io`)** webhooks (`POST /webhooks/creem`) and a 3-calls/day free tier.

---

## Tools & Resources

### 1. `calc_etsy_true_margin`
Calculate exact Etsy fees, net profit, profit margin %, ROI %, and breakeven selling price.

**Example Input:**
```json
{
  "price": 25.0,
  "cost": 8.0,
  "shipping_cost": 4.0,
  "shipping_charged": 5.0,
  "market": "US",
  "offsite_ads_tier": "15%"
}
```

**Example Output:**
```json
{
  "market": "US",
  "currency": "USD",
  "offsite_ads_tier": "15%",
  "inputs": {
    "price": 25.0,
    "cost": 8.0,
    "shipping_cost": 4.0,
    "shipping_charged": 5.0,
    "gross_revenue": 30.0
  },
  "fees_breakdown": {
    "listing_fee": 0.2,
    "transaction_fee": 1.95,
    "payment_processing_fee": 1.15,
    "regulatory_operating_fee": 0.0,
    "offsite_ads_fee": 4.5,
    "total_etsy_fees": 7.8,
    "effective_etsy_fee_rate_pct": 26.0
  },
  "profitability": {
    "total_seller_costs": 19.8,
    "net_profit": 10.2,
    "profit_margin_pct": 34.0,
    "roi_pct": 85.0,
    "breakeven_price": 11.46
  },
  "warnings": []
}
```

---

### 2. `check_trademark_risk`
Screen listing keywords against the high-risk Etsy trademark dictionary, 30-day SQLite cache, and optional external USPTO/Marker API.

**Example Input:**
```json
{
  "keywords": ["baby onesie", "handmade linen romper"],
  "nice_class": "025"
}
```

**Example Output:**
```json
{
  "overall_risk": "HIGH",
  "nice_class": "025",
  "checked_count": 2,
  "high_risk_count": 1,
  "results": [
    {
      "keyword": "baby onesie",
      "risk_level": "HIGH",
      "matched_term": "onesie",
      "category": "genericized_trademark",
      "class_code": "025",
      "class_match": true,
      "note": "Registered trademark owned by Gerber Childrenswear LLC.",
      "safe_alternative": "infant bodysuit, baby romper, one-piece baby outfit",
      "source": "private_risk_dictionary"
    },
    {
      "keyword": "handmade linen romper",
      "risk_level": "LOW",
      "matched_term": null,
      "class_code": "025",
      "note": "No match found in local high-risk Etsy trademark dictionary. External USPTO/Marker API is not configured (TRADEMARK_API_KEY unset), so live registry records were not queried.",
      "safe_alternative": "",
      "source": "local_fallback_mock",
      "external_api_configured": false,
      "from_cache": false
    }
  ],
  "disclaimer": "Disclaimer: Automated preliminary check based on public records, not legal advice."
}
```

---

### 3. `audit_seo_listing`
Audit an Etsy title, 13 tags, and description for SEO health (`0–100`) and IP/policy violations.

**Example Input:**
```json
{
  "title": "Organic Linen Baby Bodysuit, Personalized Newborn Gift, Soft Cotton Infant Romper",
  "tags": [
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
    "new mom gift"
  ],
  "description": "Soft handmade organic linen baby bodysuit sewn with care."
}
```

**Example Output:**
```json
{
  "health_score": 100,
  "grade": "A",
  "title_analysis": {
    "length": 81,
    "max_length": 140,
    "first_40_chars": "Organic Linen Baby Bodysuit, Personalize"
  },
  "tags_analysis": {
    "valid_count": 13,
    "target_count": 13,
    "overlong_tags": [],
    "duplicate_tags": [],
    "single_word_count": 0
  },
  "trademark_hits": [],
  "prohibited_hits": [],
  "issues": [],
  "recommendations": []
}
```

---

### Resource: `etsy://fee-structure/current`
Returns the current JSON fee schedules for all supported Etsy markets (`US`, `UK`, `CA`, `EU`).

---

## One-Click Client Configuration

### Remote Streamable HTTP (Claude Desktop / Cursor)

Add this to your `claude_desktop_config.json` or `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "etsy-guard": {
      "url": "https://your-etsy-guard-domain.com/mcp",
      "headers": {
        "Authorization": "Bearer eg_live_YOUR_API_KEY"
      }
    }
  }
}
```

> **Free Tier**: Omit the `Authorization` header to try up to **3 free tool calls per day** (MCP handshake and tool discovery do not count against your quota).

### Local `stdio` Mode (Self-Hosted / Development)

```json
{
  "mcpServers": {
    "etsy-guard": {
      "command": "uv",
      "args": ["--directory", "/path/to/etsy-guard-mcp", "run", "server.py"]
    }
  }
}
```

---

## Creem (`creem.io`) Billing & Webhook Integration

Configure your Creem webhook endpoint to point to:

```text
POST https://your-etsy-guard-domain.com/webhooks/creem
```

- Every incoming webhook is verified via HMAC-SHA256 (`creem-signature` header) using `CREEM_WEBHOOK_SECRET`.
- `subscription.active` / `checkout.completed` automatically provisions an `eg_live_...` API key (or records Creem's `license_key` if present) with `status = 'active'` in the local SQLite `api_keys` table.
- `subscription.canceled` / `subscription.expired` / `subscription.past_due` automatically disables the subscription's API key.
- Incoming `/mcp` requests validate `Authorization: Bearer <key>` (or `?api_key=<key>`) directly against `api_keys` in sub-millisecond time.

---

## Quick Start & Local Development

```bash
# 1. Install dependencies
uv sync

# 2. Copy environment template and sample risk dictionary (if not already present)
cp .env.example .env
cp -n data/risk_words.example.json data/risk_words.json

# 3. Run unit & HTTP/Creem webhook tests
uv run pytest -v

# 4. Launch local MCP Inspector (stdio)
uv run mcp dev server.py

# 5. Or start the remote Streamable HTTP server locally
DEV_MODE=true uv run python server.py --http --port 8000
```

---

## Docker & Cloud Run Deployment

```bash
# Build lightweight container image
docker build -t etsy-guard-mcp .

# Run locally on port 8000
docker run --rm -p 8000:8000 \
  -e PORT=8000 \
  -e DEV_MODE=true \
  etsy-guard-mcp
```

Deploy directly to **Google Cloud Run**:

```bash
gcloud run deploy etsy-guard-mcp \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars "CREEM_ENV=live,CREEM_WEBHOOK_SECRET=whsec_xxx,UPGRADE_URL=https://www.creem.io/checkout/your-product,FREE_DAILY_LIMIT=3"
```

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `MCP_TRANSPORT` | `stdio` | Transport mode: `stdio` or `streamable-http` |
| `HOST` | `0.0.0.0` | HTTP bind host |
| `PORT` | `8000` | HTTP bind port (automatically injected by Cloud Run / PaaS) |
| `DB_PATH` | `./etsy_guard.db` | Path to SQLite database file |
| `TRADEMARK_CACHE_DAYS` | `30` | Cache TTL in days for external trademark lookups |
| `TRADEMARK_API_URL` | *(empty)* | Optional external USPTO / Marker API endpoint |
| `TRADEMARK_API_KEY` | *(empty)* | Optional Bearer API key for external trademark lookup |
| `CREEM_API_KEY` | *(empty)* | Creem API key (`creem.io`) |
| `CREEM_WEBHOOK_SECRET` | *(empty)* | HMAC-SHA256 signing secret for `POST /webhooks/creem` |
| `CREEM_ENV` | `test` | Creem environment (`test` or `live`) |
| `UPGRADE_URL` | `https://www.creem.io/checkout/your-product` | Checkout URL returned when free quota is reached or key is invalid |
| `FREE_DAILY_LIMIT` | `3` | Free tool calls allowed per IP / client ID per UTC day |
| `DEV_MODE` | `false` | Set `true` to accept `test-pro-key` without DB lookup |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`; always written to `stderr`) |

---

## License & Disclaimer

Disclaimer: Automated preliminary trademark and policy checks are based on public records and curated seller heuristics and do not constitute legal advice.
