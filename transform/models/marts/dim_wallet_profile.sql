-- Grain: one row per wallet under review (hop 0), over its analysis window.
-- entity_* is set when the wallet is a labelled known service (seeds/known_entities.csv).
with g as (
    select * from {{ ref('stg_wallet_ingests') }} where hop = 0
),
w as (
    select * from {{ ref('int_wallet_transfers') }} where hop = 0
),
agg as (
    select
        wallet,
        count(*)                                                         as transfer_count,
        count(distinct tx_hash)                                          as transaction_count,
        count(*) filter (where direction = 'in')                         as inbound_count,
        count(*) filter (where direction = 'out')                        as outbound_count,
        count(distinct counterparty)                                     as unique_counterparties,
        coalesce(sum(amount) filter (where asset_symbol in ('ETH','WETH') and direction = 'in'), 0)  as eth_in,
        coalesce(sum(amount) filter (where asset_symbol in ('ETH','WETH') and direction = 'out'), 0) as eth_out,
        coalesce(sum(usd_value) filter (where direction = 'in'), 0)      as stablecoin_in_usd,
        coalesce(sum(usd_value) filter (where direction = 'out'), 0)     as stablecoin_out_usd,
        avg(usd_value)                                                   as avg_stablecoin_transfer_usd,
        count(distinct asset_address)                                    as distinct_assets,
        count(*) filter (where asset_class = 'other')                    as other_token_transfers,
        count(distinct date_trunc('day', block_time))                    as active_days,
        min(block_time)                                                  as first_seen_in_window,
        max(block_time)                                                  as last_seen_in_window
    from w
    group by wallet
)
select
    g.chain_id,
    g.address                                              as wallet,
    g.window_days,
    g.start_time                                           as window_start,
    g.end_time                                             as window_end,
    g.truncated                                            as history_truncated,
    coalesce(a.transfer_count, 0)                          as transfer_count,
    coalesce(a.transaction_count, 0)                       as transaction_count,
    coalesce(a.inbound_count, 0)                           as inbound_count,
    coalesce(a.outbound_count, 0)                          as outbound_count,
    round(a.inbound_count::numeric / nullif(a.inbound_count + a.outbound_count, 0), 3) as inbound_ratio,
    coalesce(a.unique_counterparties, 0)                   as unique_counterparties,
    round(coalesce(a.eth_in, 0), 6)                        as eth_in,
    round(coalesce(a.eth_out, 0), 6)                       as eth_out,
    round(coalesce(a.stablecoin_in_usd, 0), 2)             as stablecoin_in_usd,
    round(coalesce(a.stablecoin_out_usd, 0), 2)            as stablecoin_out_usd,
    round(a.avg_stablecoin_transfer_usd, 2)                as avg_stablecoin_transfer_usd,
    coalesce(a.distinct_assets, 0)                         as distinct_assets,
    coalesce(a.other_token_transfers, 0)                   as other_token_transfers,
    coalesce(a.active_days, 0)                             as active_days,
    round(a.transfer_count::numeric / nullif(a.active_days, 0), 2) as transfers_per_active_day,
    a.first_seen_in_window,
    a.last_seen_in_window,
    e.entity_name,
    e.entity_type,
    e.entity_source,
    g.ingested_at
from g
left join agg a on a.wallet = g.address
left join {{ ref('stg_known_entities') }} e on e.address = g.address
