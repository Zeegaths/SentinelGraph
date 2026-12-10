-- Every value transfer, ETH and ERC-20, in one shape.
-- Decision: classify each asset. Only "core" assets (ETH, WETH, WBTC, stablecoins)
-- feed the amount-based rules, because spam tokens and address-poisoning dust
-- would otherwise trigger false alarms. usd_value is only set for stablecoins
-- (1 token = 1 USD); no price feed is assumed for anything else.
with unioned as (
    select * from {{ ref('stg_eth_transfers') }}
    union all
    select * from {{ ref('stg_token_transfers') }}
)
select
    chain_id,
    transfer_id,
    tx_hash,
    block_number,
    block_time,
    from_address,
    to_address,
    asset_address,
    asset_symbol,
    amount,
    case
        when asset_address in ({% for a in var('stablecoins') %}'{{ a }}'{% if not loop.last %}, {% endif %}{% endfor %}) then 'stablecoin'
        when asset_address = 'eth'
          or asset_address in ({% for a in var('core_tokens') %}'{{ a }}'{% if not loop.last %}, {% endif %}{% endfor %}) then 'core'
        else 'other'
    end as asset_class,
    case
        when asset_address in ({% for a in var('stablecoins') %}'{{ a }}'{% if not loop.last %}, {% endif %}{% endfor %}) then amount
    end as usd_value
from unioned
