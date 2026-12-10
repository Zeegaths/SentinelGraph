"""
Ingest a wallet's on-chain history from the Etherscan V2 API into Postgres.

    uv run python -m sentinel.ingest 0xWALLET --days 90 --counterparties 10

Pulls, for the wallet under review (hop 0):
  - native ETH transactions   (account / txlist)
  - ERC-20 transfers           (account / tokentx)
then the same for its top N counterparties (hop 1), with a smaller page cap,
so the engine can check one hop out for sanctioned contact.

Idempotent: every row has a primary key and inserts use ON CONFLICT DO NOTHING.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import psycopg2.extras
import requests

from sentinel import db

log = logging.getLogger("sentinel.ingest")

API_URL = "https://api.etherscan.io/v2/api"
PAGE_SIZE = 1000          # Etherscan returns at most 10,000 rows per query window
HOP0_MAX_PAGES = 10       # up to 10,000 rows for the wallet under review
HOP1_MAX_PAGES = 1        # up to 1,000 most recent rows per counterparty
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class EtherscanError(RuntimeError):
    pass


class EtherscanClient:
    """Minimal Etherscan V2 client with throttling and retries."""

    def __init__(self, api_key: str | None = None, chain_id: int | None = None,
                 calls_per_second: float = 4.0, max_retries: int = 5):
        self.api_key = api_key or os.getenv("ETHERSCAN_API_KEY")
        if not self.api_key:
            raise EtherscanError("ETHERSCAN_API_KEY is not set. Get a free key at https://etherscan.io/myapikey")
        self.chain_id = int(chain_id or os.getenv("CHAIN_ID", "1"))
        self.min_interval = 1.0 / calls_per_second
        self.max_retries = max_retries
        self._last_call = 0.0
        self.session = requests.Session()

    def _get(self, **params):
        params.update(chainid=self.chain_id, apikey=self.api_key)
        for attempt in range(1, self.max_retries + 1):
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            try:
                resp = self.session.get(API_URL, params=params, timeout=30)
                resp.raise_for_status()
                body = resp.json()
            except (requests.RequestException, ValueError) as exc:
                err = str(exc)
            else:
                result = body.get("result")
                if body.get("status") == "1" or "jsonrpc" in body:
                    return result
                msg = f"{body.get('message')}: {result}"
                if "No transactions found" in msg or "No records found" in msg:
                    return []
                if "rate limit" not in msg.lower():
                    raise EtherscanError(msg)
                err = msg
            backoff = 2 ** attempt
            log.warning("Etherscan attempt %d/%d failed (%s). Retrying in %ds",
                        attempt, self.max_retries, err, backoff)
            time.sleep(backoff)
        raise EtherscanError(f"Etherscan failed after {self.max_retries} attempts: {err}")

    def latest_block(self) -> int:
        return int(self._get(module="proxy", action="eth_blockNumber"), 16)

    def block_at(self, ts: int) -> int:
        return int(self._get(module="block", action="getblocknobytime", timestamp=ts, closest="before"))

    def account_rows(self, action: str, address: str, start_block: int, end_block: int,
                     max_pages: int) -> tuple[list[dict], bool]:
        """Newest first. Returns (rows, truncated)."""
        rows: list[dict] = []
        for page in range(1, max_pages + 1):
            batch = self._get(module="account", action=action, address=address,
                              startblock=start_block, endblock=end_block,
                              page=page, offset=PAGE_SIZE, sort="desc")
            rows.extend(batch)
            if len(batch) < PAGE_SIZE:
                return rows, False
        return rows, True


# ---------- row mapping ----------

def _ts(v) -> datetime:
    return datetime.fromtimestamp(int(v), tz=timezone.utc)


def map_tx(chain_id: int, r: dict) -> tuple:
    return (
        chain_id, r["hash"].lower(), int(r["blockNumber"]), _ts(r["timeStamp"]),
        r["from"].lower(), (r.get("to") or "").lower() or None, int(r["value"]),
        r.get("isError", "0") == "1", r.get("functionName") or None,
    )


def map_token(chain_id: int, r: dict) -> tuple:
    tx_hash = r["hash"].lower()
    if r.get("logIndex") not in (None, ""):
        transfer_id = f"{tx_hash}:{int(r['logIndex'])}"
    else:  # older responses without logIndex: build a stable key from the transfer itself
        transfer_id = f"{tx_hash}:{r['contractAddress'].lower()}:{r['from'].lower()}:{r['to'].lower()}:{r['value']}"
    dec = r.get("tokenDecimal")
    return (
        chain_id, transfer_id, tx_hash, int(r["blockNumber"]), _ts(r["timeStamp"]),
        r["contractAddress"].lower(), r.get("tokenSymbol") or None,
        int(dec) if dec not in (None, "") else None,
        r["from"].lower(), r["to"].lower(), int(r["value"]),
    )


# ---------- load ----------

def _insert(cur, table: str, cols: str, rows: list[tuple]) -> int:
    if not rows:
        return 0
    sql = f"INSERT INTO raw.{table} ({cols}) VALUES %s ON CONFLICT DO NOTHING RETURNING 1"
    return len(psycopg2.extras.execute_values(cur, sql, rows, page_size=1000, fetch=True))


TX_COLS = "chain_id, tx_hash, block_number, block_time, from_address, to_address, value_wei, is_error, function_name"
TOKEN_COLS = ("chain_id, transfer_id, tx_hash, block_number, block_time, token_address, token_symbol, "
              "token_decimals, from_address, to_address, value_raw")


def ingest_address(client: EtherscanClient, address: str, seed: str, hop: int, days: int,
                   start_block: int, end_block: int, start_time: datetime, end_time: datetime) -> dict:
    max_pages = HOP0_MAX_PAGES if hop == 0 else HOP1_MAX_PAGES
    txs, t1 = client.account_rows("txlist", address, start_block, end_block, max_pages)
    toks, t2 = client.account_rows("tokentx", address, start_block, end_block, max_pages)
    with db.connect() as conn, conn.cursor() as cur:
        new_tx = _insert(cur, "transactions", TX_COLS, [map_tx(client.chain_id, r) for r in txs])
        new_tok = _insert(cur, "token_transfers", TOKEN_COLS, [map_token(client.chain_id, r) for r in toks])
        cur.execute("""
            INSERT INTO raw.wallet_ingests
              (chain_id, address, hop, seed_address, window_days, start_block, end_block,
               start_time, end_time, tx_rows, token_rows, truncated)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (chain_id, address, seed_address) DO UPDATE SET
              hop = EXCLUDED.hop, window_days = EXCLUDED.window_days,
              start_block = EXCLUDED.start_block, end_block = EXCLUDED.end_block,
              start_time = EXCLUDED.start_time, end_time = EXCLUDED.end_time,
              tx_rows = EXCLUDED.tx_rows, token_rows = EXCLUDED.token_rows,
              truncated = EXCLUDED.truncated, ingested_at = now()
        """, (client.chain_id, address, hop, seed, days, start_block, end_block,
              start_time, end_time, len(txs), len(toks), t1 or t2))
    return {"address": address, "hop": hop, "transactions": len(txs), "token_transfers": len(toks),
            "new_rows": new_tx + new_tok, "truncated": t1 or t2}


def top_counterparties(address: str, limit: int) -> list[str]:
    """Most frequent counterparties of the wallet, from what was just ingested."""
    rows = db.query("""
        WITH t AS (
            SELECT from_address, to_address FROM raw.transactions
            WHERE from_address = %(a)s OR to_address = %(a)s
            UNION ALL
            SELECT from_address, to_address FROM raw.token_transfers
            WHERE from_address = %(a)s OR to_address = %(a)s
        ),
        c AS (
            SELECT CASE WHEN from_address = %(a)s THEN to_address ELSE from_address END AS cp
            FROM t
        )
        SELECT cp, count(*) AS n
        FROM c
        WHERE cp IS NOT NULL AND cp <> %(a)s
        GROUP BY cp
        ORDER BY n DESC, cp
        LIMIT %(limit)s
    """, {"a": address, "limit": limit})
    return [r["cp"] for r in rows if r["cp"] and r["cp"] != "0x0000000000000000000000000000000000000000"]


def ingest_wallet(address: str, days: int = 90, counterparties: int = 10,
                  client: EtherscanClient | None = None) -> dict:
    """Pull the wallet (hop 0) and its top counterparties (hop 1) for the last `days` days."""
    if not ADDRESS_RE.match(address or ""):
        raise ValueError(f"Not a valid Ethereum address: {address!r}")
    if not 1 <= days <= 365:
        raise ValueError("days must be between 1 and 365")
    address = address.lower()
    client = client or EtherscanClient()
    db.init_raw_schema()

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=days)
    end_block = client.latest_block()
    start_block = client.block_at(int(start_time.timestamp()))

    log.info("Ingesting %s, last %d days (blocks %d to %d)", address, days, start_block, end_block)
    results = [ingest_address(client, address, address, 0, days, start_block, end_block, start_time, end_time)]
    for cp in top_counterparties(address, counterparties):
        try:
            results.append(ingest_address(client, cp, address, 1, days, start_block, end_block,
                                          start_time, end_time))
        except EtherscanError as exc:  # one bad counterparty should not sink the whole pull
            log.warning("Skipping counterparty %s: %s", cp, exc)
    summary = {
        "address": address, "window_days": days,
        "start_block": start_block, "end_block": end_block,
        "wallet": results[0], "counterparties_ingested": len(results) - 1,
        "truncated": any(r["truncated"] for r in results),
    }
    log.info("Done: %s", summary)
    return summary


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="Ingest an Ethereum wallet's history from Etherscan")
    p.add_argument("address")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--counterparties", type=int, default=10)
    a = p.parse_args()
    try:
        ingest_wallet(a.address, a.days, a.counterparties)
    except (ValueError, EtherscanError) as exc:
        sys.exit(f"Error: {exc}")


if __name__ == "__main__":
    main()
