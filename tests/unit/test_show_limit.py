"""IRIS refuses LIMIT on a SELECT that has no FROM (SQLCODE -422, "cannot contain an INTO
clause"), so `dbt show --inline "select 1"` failed. Such a query is limited from outside."""
import pathlib
import unittest

import jinja2

from dbt.adapters.iris import impl

MACRO = pathlib.Path(impl.__file__).parents[2] / "include/iris/macros/adapters/show.sql"


class TestLimitNeedsSubquery(unittest.TestCase):
    def test_select_without_from(self):
        for sql in (
            "select 1 as a",
            "select 1, 2",
            "select 1 as a union all select 2",
            "select (select max(a) from t) as n",
            "with x as (select a from t) select 1 as b",
            "select 'from' as \"from\" -- from t\n/* from t */",
        ):
            self.assertTrue(impl.limit_needs_subquery(sql), sql)

    def test_other_queries_keep_the_plain_limit(self):
        for sql in (
            "select a from t",
            "with x as (select 1 as a) select a from x",
            "select 1 as a union all select a from t",
            # IRIS rejects ORDER BY inside a subquery without TOP, so this one is left alone
            "select 1 as a order by 1",
        ):
            self.assertFalse(impl.limit_needs_subquery(sql), sql)


class TestGetLimitSql(unittest.TestCase):
    def render(self, sql, limit):
        class Adapter:
            limit_needs_subquery = staticmethod(impl.limit_needs_subquery)
            split_leading_ctes = staticmethod(
                lambda s: impl.split_leading_ctes(impl.flatten_nested_ctes(s))
            )

        env = jinja2.Environment(extensions=["jinja2.ext.do"])
        module = env.from_string(MACRO.read_text()).make_module({"adapter": Adapter()})
        return " ".join(str(module.iris__get_limit_sql(sql, limit)).split())

    def test_select_without_from_is_wrapped(self):
        self.assertEqual(
            self.render("select 1 as a", 5), "select * from ( select 1 as a ) as dbt_limit limit 5"
        )

    def test_leading_with_stays_outside_the_subquery(self):
        self.assertEqual(
            self.render("with x as (select 1 as a) select 2 as b", 5),
            "with x as (select 1 as a) select * from ( select 2 as b ) as dbt_limit limit 5",
        )

    def test_trailing_comment_does_not_swallow_the_bracket(self):
        self.assertTrue(self.render("select 1 -- one", 5).endswith(") as dbt_limit limit 5"))

    def test_query_with_from_is_unchanged(self):
        self.assertEqual(self.render("select a from t", 5), "select a from t limit 5")

    def test_no_limit(self):
        self.assertEqual(self.render("select 1 as a", None), "select 1 as a")
