-- Labelled addresses of known services (exchanges, DEX routers, bridges).
-- A label adds context to a score; it never changes the score.
select lower(address) as address, name as entity_name, entity_type, source as entity_source
from {{ ref('known_entities') }}
