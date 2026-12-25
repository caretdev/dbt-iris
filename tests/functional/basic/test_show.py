from dbt.tests.util import run_dbt


class TestShowWithoutFrom:
    """`dbt show` adds LIMIT, which IRIS refuses on a SELECT without FROM."""

    def rows(self, sql, *args):
        result = run_dbt(["show", "--inline", sql, *args])
        return [tuple(row.values()) for row in result.results[0].agate_table.rows]

    def test_show(self, project):
        assert self.rows("select 1 as a") == [(1,)]
        assert self.rows(
            "select (select count(*) from INFORMATION_SCHEMA.SCHEMATA where 1=0) as n"
        ) == [(0,)]
        assert self.rows("with x as (select 7 as a) select 8 as b") == [(8,)]
        assert self.rows("select 1 as a union all select 2", "--limit", "1") == [(1,)]
        assert self.rows("select 1 as a -- one") == [(1,)]
