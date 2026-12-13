-- Grain: one row per (wallet under review, rule that fired).
-- Every row carries the evidence behind it (transaction hashes, counterparties,
-- amounts) so a human can verify it on Etherscan. These are behavioural
-- indicators, never proof of wrongdoing.

{% set core_filter %}
    (asset_class = 'stablecoin' and amount >= {{ var('dust_usd') }})
    or (asset_symbol in ('ETH', 'WETH') and amount >= {{ var('dust_eth') }})
    or (asset_symbol = 'WBTC' and amount >= 0.002)
{% endset %}

with w as (
    select * from {{ ref('int_wallet_transfers') }} where hop = 0
),
ofac as (
    select address from {{ ref('stg_ofac_addresses') }}
),
meaningful as (   -- core assets above dust, the only rows amount-based rules look at
    select * from w
    where asset_class in ('core', 'stablecoin') and ({{ core_filter }})
),

-- R0: the wallet under review is itself on the OFAC list -----------------------
r0 as (
    select g.chain_id, g.address as wallet, 1 as signal_count,
           jsonb_build_array(jsonb_build_object(
               'sanctioned_address', g.address, 'source', o.source,
               'list_retrieved_on', o.retrieved_on)) as evidence
    from {{ ref('stg_wallet_ingests') }} g
    join {{ ref('stg_ofac_addresses') }} o on o.address = g.address
    where g.hop = 0
),

-- R1: direct transfers to or from an OFAC-sanctioned address -----------------
r1 as (
    select w.chain_id, w.wallet, count(*) as signal_count,
           jsonb_agg(jsonb_build_object(
               'tx_hash', w.tx_hash, 'block_time', w.block_time, 'direction', w.direction,
               'sanctioned_address', w.counterparty, 'asset', w.asset_symbol,
               'amount', round(w.amount, 6)) order by w.block_time desc) as evidence
    from w join ofac o on o.address = w.counterparty
    where w.asset_class in ('core', 'stablecoin')   -- junk tokens from or to sanctioned addresses are noise
    group by w.chain_id, w.wallet
),

-- R2: a counterparty (one hop out) dealt with a sanctioned address -----------
-- inbound_only: every linking transfer went from the sanctioned address INTO the
-- counterparty, never the other way, so the counterparty may not have chosen it.
r2 as (
    select h.chain_id, h.seed_address as wallet, count(*) as signal_count,
           bool_and(h.direction = 'in') as inbound_only,
           jsonb_agg(jsonb_build_object(
               'via_counterparty', h.wallet, 'tx_hash', h.tx_hash, 'block_time', h.block_time,
               'sanctioned_address', h.counterparty, 'direction_from_counterparty', h.direction,
               'asset', h.asset_symbol, 'amount', round(h.amount, 6)) order by h.block_time desc) as evidence
    from {{ ref('int_wallet_transfers') }} h
    join ofac o on o.address = h.counterparty
    where h.hop = 1
      and h.asset_class in ('core', 'stablecoin')  -- spam tokens sent to famous sanctioned addresses are noise
      and h.wallet not in (select address from ofac)
      and h.wallet <> h.seed_address
      and h.counterparty <> h.seed_address   -- the screened wallet itself is not one-hop exposure
    group by h.chain_id, h.seed_address
),

-- R3: rapid pass-through, funds received then mostly sent on within minutes --
r3_events as (
    select i.chain_id, i.wallet, i.tx_hash as in_tx, i.block_time as in_time,
           i.asset_symbol, i.amount as in_amount,
           sum(o.amount) as out_amount,
           jsonb_agg(o.tx_hash order by o.block_time) as out_txs,
           max(o.block_time) as last_out
    from meaningful i
    join w o
      on o.wallet = i.wallet and o.direction = 'out'
     and o.asset_address = i.asset_address
     and o.transfer_id <> i.transfer_id
     and o.block_time >= i.block_time
     and o.block_time <= i.block_time + interval '{{ var("rapid_window_minutes") }} minutes'
    where i.direction = 'in'
    group by i.chain_id, i.wallet, i.transfer_id, i.tx_hash, i.block_time, i.asset_symbol, i.amount
    having sum(o.amount) >= {{ var('rapid_share') }} * i.amount
),
r3 as (
    select chain_id, wallet, count(*) as signal_count,
           jsonb_agg(jsonb_build_object(
               'in_tx', in_tx, 'in_time', in_time, 'asset', asset_symbol,
               'in_amount', round(in_amount, 6), 'out_amount', round(out_amount, 6),
               'out_txs', out_txs,
               'minutes_to_exit', round(extract(epoch from last_out - in_time)::numeric / 60, 1))
               order by in_time desc) as evidence
    from r3_events
    group by chain_id, wallet
),

-- R4: burst, unusually many transfers within any rolling 60 minutes -------------
-- A rolling window, not clock hours: 35 transfers from 10:40 to 11:15 is one burst.
r4_windows as (
    select chain_id, wallet, tx_hash, block_time,
           count(*) over (partition by wallet order by block_time
                          range between current row and interval '60 minutes' following) as transfers_next_hour
    from w
),
r4_starts as (   -- windows that qualify, then group overlapping ones into episodes
    select *,
           case when lag(block_time) over (partition by wallet order by block_time)
                     >= block_time - interval '60 minutes' then 0 else 1 end as new_episode
    from r4_windows
    where transfers_next_hour >= {{ var('burst_min_per_hour') }}
),
r4_episodes as (
    select chain_id, wallet,
           sum(new_episode) over (partition by wallet order by block_time) as episode,
           block_time, tx_hash, transfers_next_hour
    from r4_starts
),
r4_peaks as (
    select chain_id, wallet, episode,
           min(block_time) as episode_start,
           max(transfers_next_hour) as peak_transfers_in_60_min,
           jsonb_path_query_array(jsonb_agg(tx_hash order by block_time), '$[0 to 4]') as sample_txs
    from r4_episodes
    group by chain_id, wallet, episode
),
r4 as (
    select chain_id, wallet, count(*) as signal_count,
           jsonb_agg(jsonb_build_object(
               'episode_start', episode_start,
               'peak_transfers_in_60_min', peak_transfers_in_60_min,
               'sample_txs', sample_txs)
               order by peak_transfers_in_60_min desc) as evidence
    from r4_peaks
    group by chain_id, wallet
),

-- R5: transfers far larger than the wallet's own normal ------------------------
medians as (
    select wallet, asset_address,
           percentile_cont(0.5) within group (order by amount) as median_amount
    from meaningful
    group by wallet, asset_address
    having count(*) >= 5
),
r5 as (
    select m.chain_id, m.wallet, count(*) as signal_count,
           jsonb_agg(jsonb_build_object(
               'tx_hash', m.tx_hash, 'block_time', m.block_time, 'direction', m.direction,
               'counterparty', m.counterparty, 'asset', m.asset_symbol,
               'amount', round(m.amount, 6),
               'wallet_median', round(md.median_amount::numeric, 6),
               'times_median', round((m.amount / nullif(md.median_amount, 0))::numeric, 1))
               order by m.amount desc) as evidence
    from meaningful m
    join medians md on md.wallet = m.wallet and md.asset_address = m.asset_address
    where m.amount >= {{ var('large_multiple') }} * md.median_amount
      and ((m.asset_class = 'stablecoin' and m.amount >= {{ var('large_min_usd') }})
        or (m.asset_symbol in ('ETH', 'WETH') and m.amount >= {{ var('large_min_eth') }}))
    group by m.chain_id, m.wallet
),

-- R6: fan-out, one incoming amount split to many recipients quickly ----------
r6_events as (
    select i.chain_id, i.wallet, i.tx_hash as in_tx, i.block_time as in_time,
           i.asset_symbol, i.amount as in_amount,
           count(distinct o.counterparty) as recipients,
           jsonb_agg(distinct o.counterparty) as recipient_addresses,
           jsonb_agg(distinct o.tx_hash) as out_txs
    from meaningful i
    join w o
      on o.wallet = i.wallet and o.direction = 'out'
     and o.asset_address = i.asset_address
     and o.block_time >= i.block_time
     and o.block_time <= i.block_time + interval '{{ var("fan_out_window_minutes") }} minutes'
    where i.direction = 'in'
    group by i.chain_id, i.wallet, i.tx_hash, i.block_time, i.asset_symbol, i.amount
    having count(distinct o.counterparty) >= {{ var('fan_out_min_recipients') }}
),
r6 as (
    select chain_id, wallet, count(*) as signal_count,
           jsonb_agg(jsonb_build_object(
               'in_tx', in_tx, 'in_time', in_time, 'asset', asset_symbol,
               'in_amount', round(in_amount, 6), 'recipients', recipients,
               'recipient_addresses', recipient_addresses, 'out_txs', out_txs)
               order by in_time desc) as evidence
    from r6_events
    group by chain_id, wallet
)

select chain_id, wallet, 'SANCTIONED_SELF' as rule_id, 'high' as severity, 100 as points,
       signal_count, evidence,
       'The wallet itself is on the OFAC SDN list' as summary,
       null::boolean as inbound_only
from r0
union all
select chain_id, wallet, 'SANCTIONED_DIRECT', 'high', 60,
       signal_count, evidence,
       signal_count || ' transfer(s) directly with an OFAC-sanctioned address',
       null
from r1
union all
select chain_id, wallet, 'SANCTIONED_INDIRECT', 'medium', 20, signal_count, evidence,
       signal_count || ' transfer(s) between a direct counterparty and an OFAC-sanctioned address (one hop away)'
           || case when inbound_only then ', inbound only: all sent by the sanctioned address to the counterparty' else '' end,
       inbound_only
from r2
union all
select chain_id, wallet, 'RAPID_PASS_THROUGH', 'medium', 15, signal_count, evidence,
       signal_count || ' time(s) at least {{ (var("rapid_share") * 100) | int }}% of an incoming amount left within {{ var("rapid_window_minutes") }} minutes',
       null
from r3
union all
select chain_id, wallet, 'FAN_OUT', 'medium', 15, signal_count, evidence,
       signal_count || ' incoming transfer(s) split to {{ var("fan_out_min_recipients") }}+ recipients within {{ var("fan_out_window_minutes") }} minutes',
       null
from r6
union all
select chain_id, wallet, 'LARGE_TRANSFER', 'low', 10, signal_count, evidence,
       signal_count || ' transfer(s) at least {{ var("large_multiple") }}x the wallet''s median for that asset',
       null
from r5
union all
select chain_id, wallet, 'BURST_ACTIVITY', 'low', 10, signal_count, evidence,
       signal_count || ' episode(s) of {{ var("burst_min_per_hour") }}+ transfers within 60 minutes',
       null
from r4
