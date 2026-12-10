select lower(address) as address, source, retrieved_on
from {{ ref('ofac_eth_addresses') }}
