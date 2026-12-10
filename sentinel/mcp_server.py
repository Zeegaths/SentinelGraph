"""
SentinelGraph MCP server: wallet intelligence tools, resources and prompts
for AI agents.

    uv run python -m sentinel.mcp_server            # stdio (Claude Desktop, Claude Code)
    uv run python -m sentinel.mcp_server --http     # streamable HTTP on :8001/mcp

Every tool calls the same deterministic engine as the REST API. The model
orchestrates and explains; it never computes scores itself.
"""
from __future__ import annotations

import argparse
import json

from mcp.server.fastmcp import FastMCP

from sentinel import engine
from sentinel.ingest import EtherscanError

mcp = FastMCP(
    "SentinelGraph",
    instructions=(
        "SentinelGraph screens Ethereum wallets for risky behaviour. Use screen_wallet first for a "
        "new address, then the other tools for detail. Every indicator comes with transaction "
        "evidence: cite tx hashes. Never call a wallet criminal or malicious. Report behavioural "
        "indicators, separate observed facts from inferred links, and state the data coverage."
    ),
)


def _ready(address: str, days: int = 90) -> None:
    """Auto-screen an address the first time a tool sees it."""
    if engine.get_profile(address) is None:
        engine.ensure_ingested(address, days=days)


def _call(fn, address: str, *args, **kwargs):
    try:
        _ready(address)
        return fn(address, *args, **kwargs)
    except engine.SentinelError as exc:
        raise ValueError(str(exc)) from None
    except EtherscanError as exc:
        raise ValueError(f"Data source error, try again shortly: {exc}") from None


# ---------- tools ----------

@mcp.tool()
def screen_wallet(address: str, days: int = 90, refresh: bool = False) -> dict:
    """Pull an Ethereum wallet's last `days` days of activity (ETH and ERC-20) and its top
    counterparties, then return its risk score. Use this first for any new address, or with
    refresh=true to re-pull. days: 1 to 365."""
    try:
        engine.ensure_ingested(address, days=days, refresh=refresh)
        return engine.risk_score(address)
    except (engine.SentinelError, ValueError) as exc:
        raise ValueError(str(exc)) from None
    except EtherscanError as exc:
        raise ValueError(f"Data source error, try again shortly: {exc}") from None


@mcp.tool()
def get_wallet_profile(address: str) -> dict:
    """Behavioural profile of a wallet over its analysis window: transfer counts, inbound vs
    outbound, unique counterparties, ETH and stablecoin flows, active days, frequency."""
    return _call(engine.wallet_profile, address)


@mcp.tool()
def get_wallet_risk_score(address: str) -> dict:
    """Risk score (0 to 100) and level, with the indicators that produced it. Deterministic:
    the sum of points for each rule that fired, capped at 100."""
    return _call(engine.risk_score, address)


@mcp.tool()
def detect_suspicious_transactions(address: str) -> dict:
    """Unusual transaction patterns: rapid pass-through, fan-out splits, unusually large
    transfers and burst activity, each with the transactions behind it."""
    return _call(engine.suspicious_transactions, address)


@mcp.tool()
def get_wallet_relationships(address: str, limit: int = 15) -> dict:
    """The wallet's counterparties (who it transacts with most, in and out, sanctioned ones
    first), plus other screened wallets that share counterparties with it."""
    return _call(engine.relationships, address, limit=limit)


@mcp.tool()
def identify_high_risk_interactions(address: str) -> dict:
    """Contact with OFAC-sanctioned addresses: direct transfers (observed) and transfers by the
    wallet's counterparties (one hop, inferred). Includes the risk source list used."""
    return _call(engine.high_risk_interactions, address)


@mcp.tool()
def explain_wallet_risk_factors(address: str) -> dict:
    """For each risk indicator: the behaviour, the evidence (tx hashes, counterparties,
    amounts), the reason for its score, whether it is observed or inferred, and its limitations."""
    return _call(engine.explain_risk, address)


@mcp.tool()
def get_wallet_transactions(address: str, limit: int = 25, offset: int = 0) -> dict:
    """The wallet's transfers in its analysis window, newest first, paginated."""
    return _call(engine.transaction_history, address, limit=limit, offset=offset)


# ---------- resources ----------

@mcp.resource("sentinel://rules", mime_type="application/json")
def rules_resource() -> str:
    """Risk rule catalog: what each rule detects, its severity and points, and its limitations."""
    return json.dumps(engine.RULES, indent=2)


@mcp.resource("sentinel://sources", mime_type="application/json")
def sources_resource() -> str:
    """Data sources behind SentinelGraph and what they cover."""
    return json.dumps({
        "chain": "Ethereum mainnet",
        "activity": "Etherscan V2 API: native ETH transactions (txlist) and ERC-20 transfers (tokentx). "
                    "Internal transactions are not included.",
        "risk_labels": "OFAC SDN list of sanctioned Ethereum addresses, via "
                       "github.com/0xB10C/ofac-sanctioned-digital-currency-addresses",
        "amount_rules": "Only ETH, WETH, WBTC, USDC, USDT and DAI feed amount-based rules; "
                        "spam tokens are ignored to avoid address-poisoning false alarms.",
        "disclaimer": engine.DISCLAIMER,
    }, indent=2)


@mcp.resource("sentinel://wallets", mime_type="application/json")
def wallets_resource() -> str:
    """Wallets screened so far, with their scores."""
    return json.dumps(engine.screened_wallets(), indent=2)


@mcp.resource("sentinel://wallet/{address}/report", mime_type="application/json")
def wallet_report(address: str) -> str:
    """Full report for a screened wallet: profile, score and explained factors."""
    return json.dumps({
        "profile": engine.wallet_profile(address),
        "risk": engine.risk_score(address),
        "factors": engine.explain_risk(address),
    }, indent=2)


# ---------- prompts ----------

@mcp.prompt()
def screen_new_customer(address: str) -> str:
    """Onboarding check: should we accept funds from this wallet?"""
    return (
        f"A new customer wants to deposit from {address}. Screen it with SentinelGraph:\n"
        "1. Call screen_wallet.\n"
        "2. Call identify_high_risk_interactions and explain_wallet_risk_factors.\n"
        "3. Write a short onboarding note: risk level and score, each indicator with its evidence "
        "(tx hashes), observed vs inferred, data coverage, and a recommendation: proceed, enhanced "
        "due diligence, or escalate to compliance. Do not call the wallet criminal."
    )


@mcp.prompt()
def investigate_wallet(address: str, days: int = 90) -> str:
    """Full investigation of a wallet's recent behaviour."""
    return (
        f"Investigate {address} over the last {days} days with SentinelGraph:\n"
        f"1. screen_wallet(address, days={days}).\n"
        "2. get_wallet_profile, detect_suspicious_transactions, get_wallet_relationships, "
        "identify_high_risk_interactions, explain_wallet_risk_factors.\n"
        "3. Report: activity summary, unusual patterns, wallets it interacts with most, any "
        "sanctioned contact, and the evidence behind each risk indicator with tx hashes. "
        "Separate observed facts from inferred relationships, list limitations, and never "
        "present indicators as proof of wrongdoing."
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    p.add_argument("--port", type=int, default=8001)
    a = p.parse_args()
    if a.http:
        mcp.settings.host = "0.0.0.0"
        mcp.settings.port = a.port
        mcp.run(transport="streamable-http")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
