-- Each ingested wallet's transfers from its own point of view, inside its
-- analysis window. One row per (wallet, transfer). Self-transfers are dropped.
select
    g.chain_id,
    g.address                                   as wallet,
    g.seed_address,
    g.hop,
    t.transfer_id,
    t.tx_hash,
    t.block_number,
    t.block_time,
    case when t.from_address = g.address then 'out' else 'in' end as direction,
    case when t.from_address = g.address then t.to_address else t.from_address end as counterparty,
    t.asset_address,
    t.asset_symbol,
    t.asset_class,
    t.amount,
    t.usd_value
from {{ ref('stg_wallet_ingests') }} g
join {{ ref('int_transfers') }} t
  on (t.from_address = g.address or t.to_address = g.address)
 and t.chain_id = g.chain_id
 and t.block_time between g.start_time and g.end_time
where t.from_address <> t.to_address
