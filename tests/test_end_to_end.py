"""
End to end: ingest the scenario wallet with a fake Etherscan, then check the
engine, REST API and MCP server all return the same deterministic results.
Needs Postgres from .env with `dbt build` already run (see README).
"""
import json

import anyio
import pytest
from fastapi.testclient import TestClient

from fixtures import CLEAN, FakeEtherscan, SANCTIONED, SANCTIONED_2, TEST_SEEDS, WALLET, WALLET_B
from sentinel import db, engine
from sentinel.api import app
from sentinel.ingest import ingest_wallet

EXPECTED_RULES = {"SANCTIONED_DIRECT", "SANCTIONED_INDIRECT", "RAPID_PASS_THROUGH",
                  "FAN_OUT", "LARGE_TRANSFER", "BURST_ACTIVITY"}


def _remove_scenario():
    """Delete everything the scenario writes, so tests leave the database as they found it."""
    fake = FakeEtherscan().data
    hashes = [t["hash"] for t in fake.txs + fake.toks]   # match both tables: numbering shifts as the scenario grows
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM raw.transactions WHERE tx_hash = ANY(%s)", (hashes,))
        cur.execute("DELETE FROM raw.token_transfers WHERE tx_hash = ANY(%s)", (hashes,))
        cur.execute("DELETE FROM raw.wallet_ingests WHERE seed_address = ANY(%s)", (TEST_SEEDS,))
        cur.execute("DELETE FROM ofac_eth_addresses WHERE source = 'test fixture'")


@pytest.fixture(scope="module", autouse=True)
def scenario():
    _remove_scenario()   # leftovers from an interrupted run
    with db.connect() as conn, conn.cursor() as cur:
        for a in (SANCTIONED, SANCTIONED_2):
            cur.execute("INSERT INTO ofac_eth_addresses (address, source, retrieved_on) "
                        "VALUES (%s, 'test fixture', current_date)", (a,))
    try:
        ingest_wallet(WALLET, days=90, counterparties=10, client=FakeEtherscan())
        ingest_wallet(CLEAN, days=90, counterparties=0, client=FakeEtherscan())
        ingest_wallet(SANCTIONED, days=90, counterparties=0, client=FakeEtherscan())
        ingest_wallet(WALLET_B, days=90, counterparties=10, client=FakeEtherscan())
        yield
    finally:
        _remove_scenario()


def test_every_rule_fires_once_with_evidence():
    signals = {s["rule_id"]: s for s in engine.get_signals(WALLET)}
    assert set(signals) == EXPECTED_RULES
    for s in signals.values():
        assert s["signal_count"] == 1 and s["evidence"], s["rule_id"]
    assert signals["SANCTIONED_DIRECT"]["evidence"][0]["sanctioned_address"] == SANCTIONED
    rapid = signals["RAPID_PASS_THROUGH"]["evidence"][0]
    assert rapid["in_amount"] == 10000 and rapid["out_amount"] == 9600 and rapid["minutes_to_exit"] <= 30


def test_score_is_capped_sum_of_points():
    r = engine.risk_score(WALLET)
    assert sum(i["points"] for i in r["indicators"]) == 130
    assert r["risk_score"] == 100 and r["risk_level"] == "high"


def test_ordinary_wallet_only_flags_the_large_payment_it_received():
    # CLEAN received 5 payments around $500, then one of $20,000 (40x its median).
    # Only the large-transfer rule should fire, and only at low severity.
    r = engine.risk_score(CLEAN)
    assert [i["rule_id"] for i in r["indicators"]] == ["LARGE_TRANSFER"]
    assert r["risk_score"] == 10 and r["risk_level"] == "low"


def test_spam_token_does_not_drive_amount_rules():
    p = engine.wallet_profile(WALLET)["profile"]
    assert p["other_token_transfers"] == 1
    for s in engine.get_signals(WALLET):
        assert "FAKE" not in json.dumps(s["evidence"])


def test_rerun_is_idempotent():
    before = engine.wallet_profile(WALLET)["profile"]["transfer_count"]
    ingest_wallet(WALLET, days=90, counterparties=10, client=FakeEtherscan())
    assert engine.wallet_profile(WALLET)["profile"]["transfer_count"] == before


def test_api_matches_engine_and_handles_bad_input():
    c = TestClient(app)
    assert c.get(f"/wallets/{WALLET}/risk").json()["risk_score"] == engine.risk_score(WALLET)["risk_score"]
    assert c.get("/wallets/0x123/risk").status_code == 400
    assert c.get(f"/wallets/0x{'f' * 40}/profile").status_code == 404
    rel = c.get(f"/wallets/{WALLET}/relationships").json()
    assert rel["top_counterparties"][0]["is_sanctioned"] is True


def test_mcp_tools_resources_prompts():
    from mcp.shared.memory import create_connected_server_and_client_session
    from sentinel.mcp_server import mcp

    async def run():
        async with create_connected_server_and_client_session(mcp._mcp_server) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"get_wallet_profile", "get_wallet_risk_score", "detect_suspicious_transactions",
                    "get_wallet_relationships", "identify_high_risk_interactions",
                    "explain_wallet_risk_factors"} <= tools
            res = await client.call_tool("get_wallet_risk_score", {"address": WALLET})
            assert not res.isError
            assert json.loads(res.content[0].text)["risk_score"] == 100
            bad = await client.call_tool("get_wallet_risk_score", {"address": "nope"})
            assert bad.isError and "Not a valid Ethereum address" in bad.content[0].text
            rules = await client.read_resource("sentinel://rules")
            assert "SANCTIONED_DIRECT" in rules.contents[0].text
            prompts = {p.name for p in (await client.list_prompts()).prompts}
            assert {"screen_new_customer", "investigate_wallet"} <= prompts

    anyio.run(run)


def test_sanctioned_wallet_is_flagged_itself():
    r = engine.risk_score(SANCTIONED)
    assert "SANCTIONED_SELF" in [i["rule_id"] for i in r["indicators"]]
    assert r["risk_score"] == 100 and r["risk_level"] == "high"
    assert engine.high_risk_interactions(SANCTIONED)["wallet_is_sanctioned"] is True


# ---------- known-entity labels ----------

@pytest.fixture
def clean_labelled_as_exchange():
    """Label the CLEAN scenario wallet as an exchange in the known_entities seed table, then undo."""
    def run(sql):
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (CLEAN,))
    run("INSERT INTO known_entities (address, name, entity_type, source) "
        "VALUES (%s, 'Test Exchange 1', 'exchange', 'test fixture')")
    try:
        yield
    finally:
        run("DELETE FROM known_entities WHERE address = %s")


def test_unlabelled_wallet_has_no_entity():
    c = TestClient(app)
    assert c.get(f"/wallets/{WALLET}/risk").json()["entity"] is None
    assert c.get(f"/wallets/{WALLET}/profile").json()["entity"] is None


def test_known_exchange_gets_entity_and_note_but_same_score(clean_labelled_as_exchange):
    c = TestClient(app)
    risk = c.get(f"/wallets/{CLEAN}/risk").json()
    prof = c.get(f"/wallets/{CLEAN}/profile").json()
    for body in (risk, prof):
        ent = body["entity"]
        assert ent["name"] == "Test Exchange 1" and ent["type"] == "exchange"
        assert "fan-out" in ent["note"].lower() and "pass-through" in ent["note"].lower()
    # the label adds context, it never changes the score
    assert risk["risk_score"] == 10 and risk["risk_level"] == "low"
    listed = {w["wallet"]: w for w in c.get("/wallets").json()}
    assert listed[CLEAN]["entity"]["type"] == "exchange"
    assert listed[WALLET]["entity"] is None


def test_binance_14_is_in_the_seed():
    rows = db.query("SELECT entity_name, entity_type FROM stg_known_entities WHERE address = %s",
                    ("0x28c6c06298d514db089934071355e5743bf21d60",))
    assert rows == [{"entity_name": "Binance 14", "entity_type": "exchange"}]


# ---------- inbound-only sanctioned links ----------

def test_indirect_link_received_by_counterparty_is_inbound_only():
    # HUB only ever received from the sanctioned address
    r = engine.risk_score(WALLET)
    ind = next(i for i in r["indicators"] if i["rule_id"] == "SANCTIONED_INDIRECT")
    assert ind["inbound_only"] is True
    assert "inbound only" in ind["name"] and "inbound only" in ind["summary"]
    f = next(f for f in engine.explain_risk(WALLET)["factors"] if f["rule_id"] == "SANCTIONED_INDIRECT")
    assert "Unsolicited deposits" in f["limitations"] and "inbound only" in f["behaviour"]
    assert engine.high_risk_interactions(WALLET)["one_hop"]["inbound_only"] is True
    # the score is unchanged: inbound only is context, not a discount
    assert ind["points"] == 20


def test_indirect_link_with_any_outbound_transfer_is_not_inbound_only():
    # HUB_B received from AND sent to the sanctioned address
    r = engine.risk_score(WALLET_B)
    ind = next(i for i in r["indicators"] if i["rule_id"] == "SANCTIONED_INDIRECT")
    assert ind["occurrences"] == 2 and ind["inbound_only"] is False
    assert "inbound only" not in ind["name"] and "inbound only" not in ind["summary"]
    f = next(f for f in engine.explain_risk(WALLET_B)["factors"] if f["rule_id"] == "SANCTIONED_INDIRECT")
    assert "Unsolicited deposits" not in f["limitations"]


def test_spam_token_from_sanctioned_address_is_not_a_one_hop_link():
    # HUB got 3 ETH and a spam token from SANCTIONED_2; only the ETH transfer is a link
    ind = next(s for s in engine.get_signals(WALLET) if s["rule_id"] == "SANCTIONED_INDIRECT")
    assert ind["signal_count"] == 1
    assert [e["asset"] for e in ind["evidence"]] == ["ETH"]
    assert ind["evidence"][0]["sanctioned_address"] == SANCTIONED_2


def test_inbound_only_is_only_set_on_the_indirect_rule():
    for s in engine.get_signals(WALLET):
        if s["rule_id"] != "SANCTIONED_INDIRECT":
            assert s["inbound_only"] is None, s["rule_id"]
