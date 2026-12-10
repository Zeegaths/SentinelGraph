"""Postgres connection and the raw schema that ingest writes to."""
import os
from contextlib import contextmanager
from pathlib import Path

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

RAW_DDL = """
CREATE SCHEMA IF NOT EXISTS raw;

-- Native ETH transactions (Etherscan txlist). One row per transaction.
CREATE TABLE IF NOT EXISTS raw.transactions (
    chain_id      INTEGER     NOT NULL,
    tx_hash       TEXT        NOT NULL,
    block_number  BIGINT      NOT NULL,
    block_time    TIMESTAMPTZ NOT NULL,
    from_address  TEXT        NOT NULL,
    to_address    TEXT,                    -- NULL for contract creation
    value_wei     NUMERIC(78,0) NOT NULL,
    is_error      BOOLEAN     NOT NULL,
    function_name TEXT,
    PRIMARY KEY (chain_id, tx_hash)
);

-- ERC-20 transfers (Etherscan tokentx). One row per Transfer event.
CREATE TABLE IF NOT EXISTS raw.token_transfers (
    chain_id       INTEGER     NOT NULL,
    transfer_id    TEXT        NOT NULL,   -- tx_hash:log_index
    tx_hash        TEXT        NOT NULL,
    block_number   BIGINT      NOT NULL,
    block_time     TIMESTAMPTZ NOT NULL,
    token_address  TEXT        NOT NULL,
    token_symbol   TEXT,
    token_decimals INTEGER,
    from_address   TEXT        NOT NULL,
    to_address     TEXT        NOT NULL,
    value_raw      NUMERIC(78,0) NOT NULL,
    PRIMARY KEY (chain_id, transfer_id)
);

-- One row per wallet pull, so every analysis knows its window and limits.
CREATE TABLE IF NOT EXISTS raw.wallet_ingests (
    chain_id      INTEGER     NOT NULL,
    address       TEXT        NOT NULL,
    hop           INTEGER     NOT NULL,    -- 0 = wallet under review, 1 = counterparty
    seed_address  TEXT        NOT NULL,    -- the wallet under review this pull belongs to
    window_days   INTEGER     NOT NULL,
    start_block   BIGINT      NOT NULL,
    end_block     BIGINT      NOT NULL,
    start_time    TIMESTAMPTZ NOT NULL,
    end_time      TIMESTAMPTZ NOT NULL,
    tx_rows       INTEGER     NOT NULL,
    token_rows    INTEGER     NOT NULL,
    truncated     BOOLEAN     NOT NULL,    -- hit the API page cap, history is partial
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (chain_id, address, seed_address)
);
"""


def dsn() -> dict:
    missing = [k for k in ("DB_USER", "DB_PASS", "DB_NAME") if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"Missing {', '.join(missing)}. Copy .env.example to .env and fill it in.")
    return dict(
        host=os.getenv("DB_HOST", "localhost"),
        port=os.getenv("DB_PORT", "5432"),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASS"],
        dbname=os.environ["DB_NAME"],
    )


@contextmanager
def connect():
    conn = psycopg2.connect(**dsn())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_raw_schema() -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(RAW_DDL)


def query(sql: str, params=None) -> list[dict]:
    with connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
