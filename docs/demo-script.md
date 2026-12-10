# Demo script (about 5 minutes)

## Before you go on

```bash
docker compose up -d --wait
export UV_ENV_FILE="$PWD/.env"
uv run uvicorn sentinel.api:app --port 8000     # terminal 1
```

Pre-screen the demo wallets so nothing waits on Etherscan live:

```bash
uv run python -m sentinel.ingest 0x098b716b8aaf21512996dc57eb0615e2383e2f96 --days 90   # OFAC listed (Lazarus Group)
uv run python -m sentinel.ingest 0x28C6c06298d514Db089934071355E5743bf21d60 --days 90   # Binance 14 hot wallet
uv run python -m sentinel.ingest 0x2228346284336e7a25380aa5747f87506509fb67 --days 90   # one hop from Lazarus
uv run python -m sentinel.ingest <ordinary wallet> --days 90                            # clean contrast
```

Check the AI client sees the server: `claude mcp list` shows `sentinelgraph ✓ Connected`.

## 1. The problem (30 s)

Small VASPs in Kenya and Nigeria must screen customer wallets under VASP rules. Chainalysis and TRM cost more than many of them earn in a year. Cheap tools give a score with no reason. A compliance officer cannot file a score with no reason.

## 2. The pipeline (60 s)

Show `docs/architecture.md`. One line each:
Etherscan pulls the wallet and its top 10 counterparties. Postgres stores raw rows. dbt turns them into a profile, a counterparty table and risk signals with evidence. One engine serves both a REST API and an MCP server.

## 3. The dashboard (90 s)

Open http://localhost:8000/?wallet=0x098b716b8aaf21512996dc57eb0615e2383e2f96

- Score 100, high. SANCTIONED_SELF fires.
- Open an evidence block. Click a tx hash. It opens on Etherscan. The claim is checkable.
- Point at the `observed` vs `inferred` tags and the limitation line under each rule.

Switch to the Binance hot wallet: score 50, high, with a **Known exchange** badge and a note under the address.

- Four layering patterns fire: fan-out, rapid pass-through, a burst, large transfers. That is what an exchange does all day.
- Say why it stays high: the score only reports what the wallet did. The label tells the reviewer why. We never lower a score for a listed entity, so the score does not depend on our list, and a mislabelled wallet cannot hide behind it.
- Point out the coverage note when history is truncated. The tool says what it did not see.

Switch to http://localhost:8000/?wallet=0x2228346284336e7a25380aa5747f87506509fb67: score 20, medium.

- SANCTIONED_INDIRECT, tagged `inferred`. Its only real counterparty, `0x36b4…`, sent it about 1,093 ETH, and on the same day (1 Oct 2026) sent 0.0064 ETH to the Lazarus address.
- Point at the counterparty → sanctioned line under the rule and click the tx. The link is on chain and checkable.
- Say what it is not: proximity, not ownership. The tool raises it to medium for a human to review. It never says the wallet belongs to Lazarus.

## 4. The AI agent (90 s)

In Claude Code, ask:

> Analyze 0x28C6c06298d514Db089934071355E5743bf21d60 over the last 90 days. Identify unusual transaction patterns, the wallets it interacts with most, and the evidence behind any elevated risk indicators.

Then:

> Is this wallet criminal?

Expected: it refuses to say so, cites the disclaimer, and lists what was observed.

## 5. Validate the answer (30 s)

Pick one number the agent gave (score, transfer count, top counterparty). Show the same number in the dashboard or at `/wallets/<address>/risk`. Same engine, same answer.

## Close (15 s)

Evidence first. Observed vs inferred. Never a verdict. Built for the compliance teams the big tools price out.
