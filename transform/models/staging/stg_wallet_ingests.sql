select chain_id, address, hop, seed_address, window_days,
       start_block, end_block, start_time, end_time,
       tx_rows, token_rows, truncated, ingested_at
from {{ source('raw', 'wallet_ingests') }}
