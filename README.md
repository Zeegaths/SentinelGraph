# SentinelGraph

Explainable wallet risk screening for Ethereum. Built for compliance teams at small and mid-sized VASPs. Usable by people through a dashboard and by AI agents through MCP.

Give it a wallet. It pulls the last 90 days of activity, maps who the wallet deals with, checks for contact with OFAC-sanctioned addresses, flags layering-style patterns, and returns a risk score where **every indicator links to the transactions behind it**.

> SentinelGraph reports behavioural risk indicators. It never claims a wallet is criminal. Every indicator states its evidence, whether it is observed or inferred, and its limitations.

Analytic Sages Data Engineering capstone · Project 06 · Category C, Blockchain Forensics.

![Dashboard](docs/dashboard.png)

## What it does

| Question | Answer from |
|---|---|
| Who is this wallet? | Profile: transfers, in/out split, counterparties, ETH and stablecoin flows, active days |
| Has it touched sanctioned addresses? | Direct check against the OFAC SDN list, plus one hop out through its top counterparties |
| Does it move money like a layering wallet? | Rapid pass-through, fan-out splits, bursts, outsized transfers |
| Why this score? | Each rule that fired, its points, its evidence (tx hashes), its limitations |
| Who does it deal with? | Ranked counterparties, a graph, and overlap with other screened wallets |

Full rule table, data model and design decisions: [docs/architecture.md](docs/architecture.md).

## Stack

Etherscan V2 API · Python ingestion · Postgres 16 · dbt (staging, intermediate, marts, seeds, tests) · FastAPI · MCP Python SDK · vanilla JS dashboard · Docker · pytest

## Quick start

Prerequisites: Docker, [uv](https://docs.astral.sh/uv/), and a free [Etherscan API key](https://etherscan.io/myapikey).

```bash
cp .env.example .env               # set DB_PASS and ETHERSCAN_API_KEY
export UV_ENV_FILE="$PWD/.env"     # absolute path, so it works from any folder
docker compose up -d --wait        # Postgres on localhost:5434
uv sync
uv run python -c "from sentinel import db; db.init_raw_schema()"
cd transform && uv run --project .. dbt build --profiles-dir . && cd ..
uv run uvicorn sentinel.api:app --port 8000
```

Open http://localhost:8000 for the dashboard and http://localhost:8000/docs for the API.

### Everything in Docker

```bash
cp .env.example .env               # set DB_PASS and ETHERSCAN_API_KEY
docker compose --profile app up -d --build
```

The app container runs `dbt build` on start, then serves the dashboard and API on port 8000. The same command works on any VM for a hosted demo.

## Screen a wallet

Dashboard: paste the address, pick a window, press Screen. The first screen takes about a minute (11 Etherscan wallet pulls). Repeat views are instant for 6 hours.

CLI:

```bash
uv run python -m sentinel.ingest 0xWALLET --days 90 --counterparties 10
```

API:

```bash
curl -X POST "http://localhost:8000/wallets/0xWALLET/screen?days=90"
curl "http://localhost:8000/wallets/0xWALLET/explain"
```

## Test wallets

| Address | What it is | Expected |
|---|---|---|
| `0x098b716b8aaf21512996dc57eb0615e2383e2f96` | Lazarus Group (OFAC listed) | 100, high. SANCTIONED_SELF only |
| `0x28C6c06298d514Db089934071355E5743bf21d60` | Binance 14 hot wallet | 50, high. Pattern rules from normal exchange flow; Known exchange label |
| `0xb699fc59cc8632906dbb391b40c625e8c3777777` | Spam bot sending junk tokens to famous addresses | Pattern rules only. Junk tokens to a sanctioned address do not count as sanctions contact |
| `0x123` | Invalid input | HTTP 400 |

Results depend on the 90-day window, so counts shift as the window moves.

## API

| Method | Path | Returns |
|---|---|---|
| GET | `/health` | Service status |
| GET | `/rules` | Rule catalog with severity, points, basis, limitations |
| GET | `/wallets` | Wallets screened so far with scores |
| POST | `/wallets/{address}/screen?days=90&refresh=false` | Pulls history if missing or stale, returns risk score |
| GET | `/wallets/{address}/profile` | Behaviour profile and coverage window |
| GET | `/wallets/{address}/risk` | Score, level, indicators |
| GET | `/wallets/{address}/explain` | Each factor with evidence, reason and limitation |
| GET | `/wallets/{address}/suspicious-transactions` | Pattern rules with evidence |
| GET | `/wallets/{address}/high-risk-interactions` | Sanctions exposure: self, direct, one hop |
| GET | `/wallets/{address}/relationships?limit=15` | Top counterparties, graph, shared counterparties |
| GET | `/wallets/{address}/transactions?limit=25&offset=0` | Transfer history |

Errors: `400` bad address or parameters, `404` wallet not screened yet, `502` Etherscan failure.

## Connect an AI agent (MCP)

Claude Code, from the repo root:

```bash
claude mcp add sentinelgraph -e UV_ENV_FILE="$PWD/.env" -- uv run --project "$PWD" python -m sentinel.mcp_server
```

Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "sentinelgraph": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/sentinelgraph", "python", "-m", "sentinel.mcp_server"],
      "env": { "UV_ENV_FILE": "/path/to/sentinelgraph/.env" }
    }
  }
}
```

Remote clients: `uv run python -m sentinel.mcp_server --http` serves streamable HTTP at `http://localhost:8001/mcp`.

**Tools:** `screen_wallet`, `get_wallet_profile`, `get_wallet_risk_score`, `detect_suspicious_transactions`, `get_wallet_relationships`, `identify_high_risk_interactions`, `explain_wallet_risk_factors`, `get_wallet_transactions`. Every tool screens the wallet first if it has not been screened.

**Resources:** `sentinel://rules`, `sentinel://sources`, `sentinel://wallets`, `sentinel://wallet/{address}/report`

**Prompts:** `screen_new_customer`, `investigate_wallet`

Try:

> Analyze 0x28C6c06298d514Db089934071355E5743bf21d60 over the last 30 days. Identify unusual transaction patterns, the wallets it interacts with most, and the evidence behind any elevated risk indicators.

## Data sources

| Source | Use | Notes |
|---|---|---|
| [Etherscan V2 API](https://docs.etherscan.io/) | Native ETH transactions and ERC-20 transfers | Free tier, 5 calls/s, 10,000 row window per query |
| [OFAC SDN ETH addresses](https://github.com/0xB10C/ofac-sanctioned-digital-currency-addresses) | Sanctions list, loaded as a dbt seed | 123 addresses, snapshot date stored per row |
| Known entities (`transform/seeds/known_entities.csv`) | Labels for exchanges and other known services | Hand-curated from Etherscan public name tags. Add a row (`address,name,entity_type,source`; type is `exchange`, `dex`, `bridge` or `service`), then `dbt seed`. A label adds a badge and a note; it never changes the score |

## Tests

```bash
uv run pytest -q                                          # needs Postgres up and dbt build done
cd transform && uv run --project .. dbt test --profiles-dir .
```

pytest ingests a scripted scenario through a fake Etherscan client and checks that every rule fires once with the right evidence, the score math and cap, a clean wallet scoring low, a listed wallet flagged on itself, spam tokens kept out of value rules, idempotent reruns, API and MCP parity, and the MCP tools, resources and prompts. dbt tests cover keys, nulls, accepted values and one row per wallet per rule.

## Limitations

Ethereum mainnet only. No internal transactions. Busy wallets are capped at their most recent 10,000 rows per query, and the coverage note says when that happens. No ETH price feed, so USD is shown for stablecoins only. Indirect exposure covers one hop and the top 10 counterparties. Thresholds are starting points and need tuning against labelled data.

## Layout

```
sentinel/       ingest.py · db.py · engine.py · api.py · mcp_server.py
transform/      dbt project: models/{staging,intermediate,marts} · seeds · macros
ui/             dashboard served at /
tests/          fixtures + end to end tests
docs/           architecture.md · demo-script.md
```
