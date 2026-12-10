{% test unique_combination(model, column_a, column_b) %}
select {{ column_a }}, {{ column_b }}, count(*)
from {{ model }}
group by 1, 2
having count(*) > 1
{% endtest %}
