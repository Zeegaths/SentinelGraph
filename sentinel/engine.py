"""
The intelligence engine: deterministic wallet profiles, risk scores and
explanations, read from the dbt marts. Every number here comes from SQL over
ingested on-chain data. The AI client only calls these functions; it never
computes scores itself.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sentinel import db

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
EVIDENCE_LIMIT = 5        # evidence items shown per signal; the full list stays in the database
STALE_AFTER = timedelta(hours=6)

DISCLAIMER = (
    "Behavioural risk indicators, not proof of wrongdoing or ownership. "
    "Every indicator links to on-chain transactions a human should review before acting."
)

# The rule catalog: what each rule detects, why it matters, and what it cannot tell you.
RULES = {
    "SANCTIONED_SELF": {
        "name": "Wallet is on the sanctions list",
        "severity": "high", "points": 100, "basis": "observed",
        "detects": "The wallet under review is itself an address on the OFAC SDN list.",
        "why": "Regulated firms generally may not transact with a listed address at all.",
        "limitations": "Only as current as the list snapshot (see sentinel://sources). Being listed "
                       "says nothing about who controls the wallet today.",
    },
    "SANCTIONED_DIRECT": {
        "name": "Direct contact with a sanctioned address",
        "severity": "high", "points": 60, "basis": "observed",
        "detects": "Any transfer between the wallet and an address on the OFAC SDN list.",
        "why": "Dealing with sanctioned parties is a legal red line for regulated firms.",
        "limitations": "The list covers only addresses OFAC has published. Unlisted addresses of the "
                       "same actors are missed. A sanctioned party can also send funds to a wallet "
                       "without the owner's consent (dusting).",
    },
    "SANCTIONED_INDIRECT": {
        "name": "Sanctioned contact one hop away",
        "severity": "medium", "points": 20, "basis": "inferred",
        "detects": "A direct counterparty of the wallet transferred with an OFAC-sanctioned address.",
        "why": "Funds may have passed through an intermediary on their way to or from a sanctioned party.",
        "limitations": "Proximity is not ownership or intent. Large services (exchanges, routers) touch "
                       "many addresses. Only the top counterparties are checked, each with up to "
                       "1,000 recent transfers. Only ETH, WETH, WBTC and major stablecoins count; "
                       "unlisted tokens (spam, message tokens) are ignored.",
    },
    "RAPID_PASS_THROUGH": {
        "name": "Rapid pass-through",
        "severity": "medium", "points": 15, "basis": "observed",
        "detects": "At least 80% of an incoming amount (same asset) leaves within 30 minutes.",
        "why": "Funds that only pass through a wallet are typical of layering, where money is moved "
               "quickly to obscure its origin.",
        "limitations": "Market makers, payment processors and bots also forward funds quickly.",
    },
    "FAN_OUT": {
        "name": "Fan-out split",
        "severity": "medium", "points": 15, "basis": "observed",
        "detects": "One incoming transfer followed by transfers of the same asset to 5+ recipients within 60 minutes.",
        "why": "Splitting funds across many wallets is a common layering step.",
        "limitations": "Payroll, airdrops and treasury distributions look the same.",
    },
    "LARGE_TRANSFER": {
        "name": "Unusually large transfer",
        "severity": "low", "points": 10, "basis": "observed",
        "detects": "A transfer at least 10x the wallet's own median for that asset, and at least "
                   "$10,000 (stablecoins) or 5 ETH.",
        "why": "A sudden jump from a wallet's normal pattern can indicate a change in who controls it "
               "or what it is used for.",
        "limitations": "Needs 5+ prior transfers of the asset. Legitimate one-off purchases also trigger it. "
                       "No price feed is used for ETH, so value is judged in ETH.",
    },
    "BURST_ACTIVITY": {
        "name": "Burst activity",
        "severity": "low", "points": 10, "basis": "observed",
        "detects": "30+ transfers within any rolling 60-minute window.",
        "why": "Unusually high frequency points to automation, which can be used to move funds at scale.",
        "limitations": "Trading bots, arbitrage and smart wallets are often legitimately this active.",
    },
}

LEVELS = [(50, "high"), (20, "medium"), (1, "low"), (0, "none")]

# Context for wallets that are labelled known services (transform/seeds/known_entities.csv).
# A label never changes the score; it tells the reviewer how to read it.
ENTITY_NOTES = {
    "exchange": "Known exchange wallet. Fan-out and rapid pass-through are normal for exchanges, "
                "which receive deposits and pay out withdrawals all day. The score is kept as "
                "computed; read those indicators as expected exchange operations, not layering.",
}
ENTITY_NOTE_DEFAULT = ("Known service wallet. High volume, many counterparties and fast "
                       "movement of funds are expected for a service. The score is kept as computed.")

INBOUND_ONLY_LIMITATION = (
    " Inbound only: every linking transfer was sent by the sanctioned address to the counterparty, "
    "never the other way. Unsolicited deposits (dust, token messages) are common for well-known "
    "addresses, so the counterparty may not have chosen this contact."
)


class SentinelError(ValueError):
    """Bad input or missing data. Carries a message safe to show to users and agents."""


def _norm(address: str) -> str:
    if not isinstance(address, str) or not ADDRESS_RE.match(address.strip()):
        raise SentinelError(f"Not a valid Ethereum address: {address!r}. Expected 0x followed by 40 hex characters.")
    return address.strip().lower()


def _clean(v):
    """Make database values JSON friendly."""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    return v


def _level(score: int) -> str:
    return next(name for floor, name in LEVELS if score >= floor)


def _entity(row: dict) -> dict | None:
    """The known-entity label of a wallet, or None. Reads entity_* columns from dim_wallet_profile."""
    if not row.get("entity_name"):
        return None
    t = row["entity_type"]
    return {"name": row["entity_name"], "type": t, "source": row.get("entity_source"),
            "note": ENTITY_NOTES.get(t, ENTITY_NOTE_DEFAULT)}


def _indicator_name(s: dict) -> str:
    name = RULES[s["rule_id"]]["name"]
    return name + " (inbound only)" if s.get("inbound_only") else name


# ---------- data access ----------

def get_profile(address: str) -> dict | None:
    a = _norm(address)
    rows = db.query("SELECT * FROM dim_wallet_profile WHERE wallet = %s", (a,))
    return _clean(rows[0]) if rows else None


def ensure_ingested(address: str, days: int = 90, refresh: bool = False, client=None) -> dict:
    """Pull the wallet from Etherscan if it is missing, stale, or the window changed."""
    from sentinel.ingest import ingest_wallet

    a = _norm(address)
    profile = get_profile(a)
    fresh = False
    if profile and not refresh and profile["window_days"] == days:
        ingested = datetime.fromisoformat(profile["ingested_at"])
        fresh = datetime.now(timezone.utc) - ingested < STALE_AFTER
    if not fresh:
        ingest_wallet(a, days=days, client=client)
        profile = get_profile(a)
    return profile


def _require_profile(address: str) -> dict:
    p = get_profile(address)
    if p is None:
        raise SentinelError(
            f"No data for {address}. Screen it first (screen_wallet / POST /wallets/{{address}}/screen).")
    return p


def get_signals(address: str) -> list[dict]:
    a = _norm(address)
    rows = db.query("""
        SELECT rule_id, severity, points, signal_count, summary, evidence, inbound_only
        FROM fct_risk_signals WHERE wallet = %s ORDER BY points DESC, rule_id
    """, (a,))
    return [_clean(r) for r in rows]


# ---------- tools ----------

def wallet_profile(address: str) -> dict:
    p = _require_profile(address)
    return {"wallet": p["wallet"], "entity": _entity(p), "profile": p, "coverage": _coverage(p)}


def _coverage(p: dict) -> dict:
    note = (f"Covers the last {p['window_days']} days "
            f"({p['window_start'][:10]} to {p['window_end'][:10]}), native ETH and ERC-20 transfers. "
            "Internal transactions are not included.")
    if p["history_truncated"]:
        note += " History was truncated by the API page cap, so older activity in the window may be missing."
    return {"window_days": p["window_days"], "window_start": p["window_start"],
            "window_end": p["window_end"], "history_truncated": p["history_truncated"], "note": note}


def risk_score(address: str) -> dict:
    p = _require_profile(address)
    signals = get_signals(address)
    score = min(100, sum(s["points"] for s in signals))
    return {
        "wallet": p["wallet"],
        "risk_score": score,
        "risk_level": _level(score),
        "entity": _entity(p),
        "scoring": "Sum of points for each rule that fired (each rule counts once), capped at 100. "
                   "Levels: 50+ high, 20 to 49 medium, 1 to 19 low, 0 none.",
        "indicators": [{"rule_id": s["rule_id"], "name": _indicator_name(s),
                        "severity": s["severity"], "points": s["points"],
                        "occurrences": s["signal_count"], "summary": s["summary"],
                        "basis": RULES[s["rule_id"]]["basis"],
                        **({"inbound_only": bool(s["inbound_only"])}
                           if s["rule_id"] == "SANCTIONED_INDIRECT" else {})} for s in signals],
        "coverage": _coverage(p),
        "disclaimer": DISCLAIMER,
    }


def explain_risk(address: str) -> dict:
    p = _require_profile(address)
    out = []
    for s in get_signals(address):
        rule = RULES[s["rule_id"]]
        limitations = rule["limitations"]
        if s.get("inbound_only"):
            limitations += INBOUND_ONLY_LIMITATION
        out.append({
            "rule_id": s["rule_id"],
            "behaviour": _indicator_name(s) + ": " + s["summary"],
            "evidence": s["evidence"][:EVIDENCE_LIMIT],
            "evidence_total": len(s["evidence"]),
            "reason_for_score": f"{rule['severity'].capitalize()} severity, {s['points']} points. {rule['why']}",
            "basis": rule["basis"],
            "limitations": limitations,
            **({"inbound_only": bool(s["inbound_only"])} if s["rule_id"] == "SANCTIONED_INDIRECT" else {}),
        })
    return {"wallet": p["wallet"], "entity": _entity(p), "factors": out, "coverage": _coverage(p), "disclaimer": DISCLAIMER}


def suspicious_transactions(address: str) -> dict:
    p = _require_profile(address)
    patterns = [s for s in get_signals(address)
                if s["rule_id"] in ("RAPID_PASS_THROUGH", "FAN_OUT", "LARGE_TRANSFER", "BURST_ACTIVITY")]
    return {"wallet": p["wallet"],
            "patterns": [{"rule_id": s["rule_id"], "name": RULES[s["rule_id"]]["name"],
                          "summary": s["summary"], "evidence": s["evidence"][:EVIDENCE_LIMIT],
                          "evidence_total": len(s["evidence"])} for s in patterns],
            "coverage": _coverage(p), "disclaimer": DISCLAIMER}


def high_risk_interactions(address: str) -> dict:
    p = _require_profile(address)
    sig = {s["rule_id"]: s for s in get_signals(address)}
    listed = sig.get("SANCTIONED_SELF")
    direct, indirect = sig.get("SANCTIONED_DIRECT"), sig.get("SANCTIONED_INDIRECT")
    src = db.query("SELECT DISTINCT source, retrieved_on FROM stg_ofac_addresses")
    return {
        "wallet": p["wallet"],
        "wallet_is_sanctioned": bool(listed),
        "direct": {"observed": bool(direct), "count": direct["signal_count"] if direct else 0,
                   "evidence": direct["evidence"][:EVIDENCE_LIMIT] if direct else []},
        "one_hop": {"observed": bool(indirect), "count": indirect["signal_count"] if indirect else 0,
                    "evidence": indirect["evidence"][:EVIDENCE_LIMIT] if indirect else [],
                    "inbound_only": bool(indirect["inbound_only"]) if indirect else None,
                    "note": "Inferred from counterparties' activity. Proximity is not ownership."},
        "risk_sources": _clean(src),
        "coverage": _coverage(p), "disclaimer": DISCLAIMER,
    }


def relationships(address: str, limit: int = 15) -> dict:
    p = _require_profile(address)
    a = p["wallet"]
    cps = db.query("""
        SELECT counterparty, transfer_count, inbound_count, outbound_count,
               eth_in, eth_out, stablecoin_in_usd, stablecoin_out_usd,
               first_interaction, last_interaction, is_sanctioned, counterparty_ingested
        FROM fct_wallet_counterparties WHERE wallet = %s
        ORDER BY is_sanctioned DESC, transfer_count DESC LIMIT %s
    """, (a, limit))
    # Wallets under review that share counterparties with this one (possible clusters)
    shared = db.query("""
        SELECT b.wallet AS other_wallet, count(*) AS shared_counterparties,
               array_agg(b.counterparty ORDER BY b.transfer_count DESC) AS via
        FROM fct_wallet_counterparties a
        JOIN fct_wallet_counterparties b ON a.counterparty = b.counterparty AND b.wallet <> a.wallet
        WHERE a.wallet = %s
        GROUP BY b.wallet ORDER BY shared_counterparties DESC LIMIT 10
    """, (a,))
    total = db.query("SELECT count(*) AS n FROM fct_wallet_counterparties WHERE wallet = %s", (a,))[0]["n"]
    return {
        "wallet": a,
        "counterparty_count": total,
        "top_counterparties": _clean(cps),
        "shared_counterparties_with_other_screened_wallets": _clean(shared),
        "graph": {
            "nodes": [{"id": a, "type": "wallet"}] + [
                {"id": c["counterparty"], "type": "sanctioned" if c["is_sanctioned"] else "counterparty"}
                for c in cps],
            "edges": [{"source": a, "target": c["counterparty"], "transfers": c["transfer_count"],
                       "inbound": c["inbound_count"], "outbound": c["outbound_count"]} for c in cps],
        },
        "note": "Shared counterparties can mean related wallets, or just a popular service both use.",
        "coverage": _coverage(p),
    }


def transaction_history(address: str, limit: int = 25, offset: int = 0) -> dict:
    p = _require_profile(address)
    rows = db.query("""
        SELECT tx_hash, block_time, direction, counterparty, asset_symbol, asset_class, amount, usd_value
        FROM int_wallet_transfers WHERE wallet = %s AND hop = 0
        ORDER BY block_time DESC, transfer_id LIMIT %s OFFSET %s
    """, (p["wallet"], limit, offset))
    return {"wallet": p["wallet"], "transfers": _clean(rows), "limit": limit, "offset": offset,
            "total": p["transfer_count"], "coverage": _coverage(p)}


def screened_wallets() -> list[dict]:
    rows = db.query("""
        SELECT p.wallet, p.window_days, p.transfer_count, p.ingested_at,
               p.entity_name, p.entity_type, p.entity_source,
               least(100, coalesce(sum(s.points), 0)) AS risk_score
        FROM dim_wallet_profile p LEFT JOIN fct_risk_signals s ON s.wallet = p.wallet
        GROUP BY p.wallet, p.window_days, p.transfer_count, p.ingested_at,
                 p.entity_name, p.entity_type, p.entity_source
        ORDER BY p.ingested_at DESC
    """)
    out = _clean(rows)
    for r in out:
        r["risk_level"] = _level(int(r["risk_score"]))
        r["entity"] = _entity(r)
        for k in ("entity_name", "entity_type", "entity_source"):
            del r[k]
    return out
