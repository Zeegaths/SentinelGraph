# Architecture

```mermaid
flowchart LR
    subgraph Sources
        ES[Etherscan V2 API<br/>txlist + tokentx]
        OFAC[OFAC SDN list<br/>ETH addresses]
    end

    subgraph Ingestion["Ingestion (Python)"]
        ING[sentinel.ingest<br/>hop 0 wallet + top 10 counterparties]
    end

    subgraph Warehouse["Postgres"]
        RAW[(raw.transactions<br/>raw.token_transfers<br/>raw.wallet_ingests)]
        SEED[(ofac_eth_addresses<br/>dbt seed)]
        subgraph dbt["dbt models (views)"]
            STG[staging<br/>stg_eth_transfers<br/>stg_token_transfers<br/>stg_ofac_addresses]
            INT[intermediate<br/>int_transfers<br/>int_wallet_transfers]
            MART[marts<br/>dim_wallet_profile<br/>fct_wallet_counterparties<br/>fct_risk_signals]
        end
    end

    subgraph Serving
        ENG[sentinel.engine<br/>scoring + explanations]
        API[FastAPI<br/>REST + dashboard]
        MCP[MCP server<br/>8 tools, 4 resources, 2 prompts]
    end

    UI[Investigator dashboard]
    AI[AI client<br/>Claude Code / Claude Desktop]

    ES --> ING --> RAW
    OFAC --> SEED
    RAW --> STG
    SEED --> STG
    STG --> INT --> MART
    MART --> ENG
    ENG --> API --> UI
    ENG --> MCP --> AI
    API -. screen on demand .-> ING
    MCP -. screen on demand .-> ING
```

## Design decisions

| Decision | Why |
|---|---|
| Etherscan V2 instead of raw RPC logs | One call returns a wallet's full transfer history. Free RPC tiers cap `eth_getLogs` at 10 blocks, which makes per-wallet history impractical. |
| Every dbt model is a view | A new ingest shows up in scores instantly. No `dbt run` between screening a wallet and asking about it. |
| Rules in SQL, scoring in Python | Rules stay auditable and testable with dbt. Python only sums points and formats explanations, so the API and MCP server can never disagree. |
| One engine, two front doors | API and MCP call the same `sentinel.engine` functions. A test checks they return identical results. |
| Evidence stored as jsonb on each signal | Every indicator carries the transactions behind it, so an explanation is a lookup, not a guess. |
| Stablecoin and core token allowlist | Spam tokens and address poisoning transfers are kept but excluded from value rules. Without this, fake "USDT" airdrops trip LARGE_TRANSFER. |
| One hop, top 10 counterparties | Indirect sanctions exposure without crawling the whole graph. Bounded cost per screen (about 11 Etherscan wallet pulls). |
| Re-screen after 6 hours | Cached results are reused for repeat questions. `refresh=true` forces a new pull. |

## Data model

**raw.transactions** · one row per native ETH transaction. Key: `(chain_id, tx_hash)`.
`block_number, block_time, from_address, to_address, value_wei NUMERIC(78,0), is_error, function_name`

**raw.token_transfers** · one row per ERC-20 transfer. Key: `(chain_id, transfer_id)` where `transfer_id = tx_hash:logIndex`.
`token_address, token_symbol, token_decimals, raw_amount, from_address, to_address, block_time`

**raw.wallet_ingests** · one row per wallet pulled. Key: `(chain_id, address, seed_address)`.
`hop` (0 = screened wallet, 1 = counterparty), `window_days, start/end block and time, tx_rows, token_rows, truncated, ingested_at`

Inserts use `ON CONFLICT DO NOTHING`, so rerunning a screen never duplicates rows.

**fct_risk_signals** · one row per wallet per rule that fired.
`wallet, rule_id, severity, points, signal_count, evidence jsonb, summary, inbound_only`

`inbound_only` is set for SANCTIONED_INDIRECT only: true when every linking transfer went from the sanctioned address into the counterparty. It changes the wording and the limitation, not the points.

**dim_wallet_profile** carries `entity_name, entity_type, entity_source` when the wallet is in the `known_entities` seed. Labels add context (a badge, a note that fan-out and pass-through are normal for exchanges); the score is unchanged.

## Risk rules

| Rule | Severity | Points | Basis | Fires when |
|---|---|---|---|---|
| SANCTIONED_SELF | high | 100 | observed | The wallet is on the OFAC SDN list |
| SANCTIONED_DIRECT | high | 60 | observed | Any transfer to or from an OFAC address |
| SANCTIONED_INDIRECT | medium | 20 | inferred | A top counterparty transferred with an OFAC address |
| RAPID_PASS_THROUGH | medium | 15 | observed | 80%+ of an incoming amount leaves within 30 minutes |
| FAN_OUT | medium | 15 | observed | One incoming transfer followed by 5+ recipients within 60 minutes |
| LARGE_TRANSFER | low | 10 | observed | A transfer 10x the wallet's median for that asset (min $10k or 5 ETH, 5+ prior transfers) |
| BURST_ACTIVITY | low | 10 | observed | 30+ transfers within any rolling 60 minutes |

Score = sum of points of rules that fired, capped at 100. Levels: 50+ high, 20 to 49 medium, 1 to 19 low, 0 none.
Thresholds live in `transform/dbt_project.yml` vars and can be tuned without touching SQL.

## Known limitations

- Ethereum mainnet only. Internal transactions (contract calls moving ETH) are not ingested.
- History per wallet is capped at 10,000 rows by Etherscan's paging window. Very busy wallets (exchange hot wallets) get the most recent slice, and the coverage note says so.
- No USD price feed for ETH. ETH rules work in ETH; USD values are shown for stablecoins only.
- The OFAC list is a snapshot. Tornado Cash was delisted in 2025 and is not on it.
- Indirect exposure covers one hop and the top 10 counterparties only.
