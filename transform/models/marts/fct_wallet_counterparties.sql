-- Grain: one row per (wallet under review, counterparty). The wallet's relationship graph.
with w as (
    select * from {{ ref('int_wallet_transfers') }} where hop = 0
)
select
    w.chain_id,
    w.wallet,
    w.counterparty,
    count(*)                                                   as transfer_count,
    count(*) filter (where direction = 'in')                   as inbound_count,
    count(*) filter (where direction = 'out')                  as outbound_count,
    round(coalesce(sum(amount) filter (where asset_symbol in ('ETH','WETH') and direction = 'in'), 0), 6)  as eth_in,
    round(coalesce(sum(amount) filter (where asset_symbol in ('ETH','WETH') and direction = 'out'), 0), 6) as eth_out,
    round(coalesce(sum(usd_value) filter (where direction = 'in'), 0), 2)  as stablecoin_in_usd,
    round(coalesce(sum(usd_value) filter (where direction = 'out'), 0), 2) as stablecoin_out_usd,
    min(block_time)                                            as first_interaction,
    max(block_time)                                            as last_interaction,
    (o.address is not null)                                    as is_sanctioned,
    exists (
        select 1 from {{ ref('stg_wallet_ingests') }} g
        where g.address = w.counterparty and g.seed_address = w.wallet and g.hop = 1
    )                                                          as counterparty_ingested
from w
left join {{ ref('stg_ofac_addresses') }} o on o.address = w.counterparty
group by w.chain_id, w.wallet, w.counterparty, o.address
