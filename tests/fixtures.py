"""
A scripted scenario wallet and a fake Etherscan client that serves it.

The scenario is built so each risk rule should fire exactly as described,
which lets the tests check the engine end to end without network access.
"""
from __future__ import annotations

import time

USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
SPAM = "0x1111111111111111111111111111111111111111"

WALLET = "0xaaaa000000000000000000000000000000000001"
FUNDER = "0xbbbb000000000000000000000000000000000002"
HUB = "0xcccc000000000000000000000000000000000003"      # top counterparty, touched a sanctioned address
# Made-up sanctioned addresses, added to the OFAC seed table only while the tests run,
# so the suite never writes fake history for a real address someone may have screened.
SANCTIONED = "0x5a5a0000000000000000000000000000000000f1"
SANCTIONED_2 = "0x5a5a0000000000000000000000000000000000f2"
SPLITS = [f"0xdddd00000000000000000000000000000000001{i}" for i in range(6)]
CLEAN = "0xeeee000000000000000000000000000000000004"
# Second scenario for SANCTIONED_INDIRECT direction: HUB_B both receives from and sends to
# a sanctioned address, so its link is NOT inbound only (HUB's link above is).
WALLET_B = "0xaaaa0000000000000000000000000000000000b1"
HUB_B = "0xcccc0000000000000000000000000000000000b3"
TEST_SEEDS = [WALLET, CLEAN, SANCTIONED, WALLET_B]

NOW = int(time.time())
DAY = 86400


class _Builder:
    def __init__(self):
        self.txs: list[dict] = []
        self.toks: list[dict] = []
        self.n = 0

    def _h(self) -> str:
        self.n += 1
        return "0x" + f"{self.n:064x}"

    def eth(self, ts, frm, to, eth_amount):
        self.txs.append({"hash": self._h(), "blockNumber": str(20_000_000 + ts // 12), "timeStamp": str(ts),
                         "from": frm, "to": to, "value": str(int(eth_amount * 10**18)),
                         "isError": "0", "functionName": ""})

    def usdc(self, ts, frm, to, amount):
        self.toks.append({"hash": self._h(), "logIndex": "1", "blockNumber": str(20_000_000 + ts // 12),
                          "timeStamp": str(ts), "contractAddress": USDC, "tokenSymbol": "USDC",
                          "tokenDecimal": "6", "from": frm, "to": to, "value": str(int(amount * 10**6))})

    def spam(self, ts, frm, to):
        self.toks.append({"hash": self._h(), "logIndex": "3", "blockNumber": str(20_000_000 + ts // 12),
                          "timeStamp": str(ts), "contractAddress": SPAM, "tokenSymbol": "FAKE",
                          "tokenDecimal": "18", "from": frm, "to": to, "value": str(10**18)})


def build() -> _Builder:
    b = _Builder()
    t0 = NOW - 20 * DAY

    # Normal history: 5 ordinary USDC payments around $500 (sets the median)
    for i in range(5):
        b.usdc(t0 + i * DAY, WALLET, CLEAN, 450 + i * 25)

    # LARGE_TRANSFER: $20,000 to CLEAN, 40x the median
    b.usdc(t0 + 6 * DAY, WALLET, CLEAN, 20_000)

    # RAPID_PASS_THROUGH + FAN_OUT: $10,000 in, split to 6 wallets within 10 minutes
    t_in = t0 + 8 * DAY
    b.usdc(t_in, FUNDER, WALLET, 10_000)
    for i, dst in enumerate(SPLITS):
        b.usdc(t_in + 60 + i * 90, WALLET, dst, 1_600)

    # SANCTIONED_DIRECT: 1 ETH to a sanctioned address
    b.eth(t0 + 10 * DAY, WALLET, SANCTIONED, 1.0)

    # BURST_ACTIVITY: 35 small ETH transfers to HUB within one hour, deliberately
    # straddling a clock hour (starts at :40) so clock-hour bucketing would miss it
    t_burst = (t0 + 12 * DAY) // 3600 * 3600 + 40 * 60
    for i in range(35):
        b.eth(t_burst + i * 60, WALLET, HUB, 0.06)

    # SANCTIONED_INDIRECT: HUB (one hop out) received from a sanctioned address
    b.eth(t0 + 13 * DAY, SANCTIONED_2, HUB, 3.0)

    # Spam "message" token from a sanctioned address to HUB: must not count as a one-hop link
    b.spam(t0 + 13 * DAY + 600, SANCTIONED_2, HUB)

    # Scenario B: WALLET_B pays HUB_B; HUB_B receives from AND sends to a sanctioned address
    b.eth(t0 + 2 * DAY, WALLET_B, HUB_B, 0.5)
    b.eth(t0 + 3 * DAY, SANCTIONED_2, HUB_B, 0.2)
    b.eth(t0 + 4 * DAY, HUB_B, SANCTIONED_2, 1.0)

    # Address-poisoning spam token: must not drive amount rules
    b.spam(t0 + 14 * DAY, "0x9999000000000000000000000000000000000009", WALLET)
    return b


class FakeEtherscan:
    """Serves the scenario through the same interface as EtherscanClient."""

    def __init__(self):
        self.chain_id = 1
        self.data = build()

    def latest_block(self) -> int:
        return 20_000_000 + NOW // 12

    def block_at(self, ts: int) -> int:
        return 20_000_000 + ts // 12

    def account_rows(self, action, address, start_block, end_block, max_pages):
        rows = self.data.txs if action == "txlist" else self.data.toks
        hit = [r for r in rows if address in (r["from"], r["to"])
               and start_block <= int(r["blockNumber"]) <= end_block]
        return sorted(hit, key=lambda r: -int(r["timeStamp"])), False
