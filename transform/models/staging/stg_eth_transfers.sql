-- Native ETH value transfers. Failed and zero-value transactions carry no funds.
select
    chain_id,
    tx_hash || ':eth'                 as transfer_id,
    tx_hash,
    block_number,
    block_time,
    from_address,
    to_address,
    'eth'                             as asset_address,
    'ETH'                             as asset_symbol,
    value_wei / 1e18                  as amount
from {{ source('raw', 'transactions') }}
where not is_error
  and value_wei > 0
  and to_address is not null
