{#- IRIS refuses LIMIT on a SELECT without FROM (SQLCODE -422, "cannot contain an INTO clause"),
    so `dbt show` on such a query limits it from outside. Other queries get dbt's plain LIMIT. -#}
{% macro iris__get_limit_sql(sql, limit) -%}
  {%- if limit is not none and adapter.limit_needs_subquery(sql) -%}
    {%- set parts = adapter.split_leading_ctes(sql) -%}
    {{ parts[0] }}
    select * from (
      {{ parts[1] }}
    ) as dbt_limit
    limit {{ limit }}
  {%- else -%}
    {{ sql }}
    {% if limit is not none %}
    limit {{ limit }}
    {%- endif -%}
  {%- endif -%}
{%- endmacro %}
