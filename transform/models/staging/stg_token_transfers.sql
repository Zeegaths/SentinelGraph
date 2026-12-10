-- ERC-20 transfers with the amount scaled by the token's decimals.
select
    chain_id,
    transfer_id,
    tx_hash,
    block_number,
    block_time,
    from_address,
    to_address,
    token_address                                      as asset_address,
    coalesce(token_symbol, 'UNKNOWN')                  as asset_symbol,
    value_raw / power(10::numeric, coalesce(token_decimals, 18)) as amount
from {{ source('raw', 'token_transfers') }}
where value_raw > 0
