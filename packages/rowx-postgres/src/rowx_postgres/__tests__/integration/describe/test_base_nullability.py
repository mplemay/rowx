import secrets
from typing import Final

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from rowx_postgres.__tests__.integration.describe.test_base import run_checker, run_describe
from rowx_postgres._core import _catalog_queries, describe

pytestmark = [pytest.mark.db]


def verdicts(dsn: str, sql: str) -> list[tuple[bool, str]]:
    return [(c.nullable, c.reason) for c in run_describe(dsn, sql).columns]


def execute(dsn: str, *statements: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for statement in statements:
            conn.execute(statement.encode())


def test_table_columns(schema: str) -> None:
    assert verdicts(schema, "SELECT id, email FROM users") == [
        (False, "NotNullColumn"),
        (True, "NullableColumn"),
    ]


def test_computed_column(schema: str) -> None:
    assert verdicts(schema, "SELECT upper(name) FROM users") == [(True, "Computed")]


def test_not_valid_constraint(schema: str) -> None:
    assert verdicts(schema, "SELECT x FROM not_valid") == [(True, "NotValidatedConstraint")]


def test_view_column(schema: str) -> None:
    assert verdicts(schema, "SELECT user_id, name, post_id, title FROM user_posts") == [
        (False, "ViewColumn"),
        (False, "ViewColumn"),
        (True, "OuterJoin"),
        (True, "OuterJoin"),
    ]


def test_view_over_view(schema: str) -> None:
    execute(schema, "CREATE VIEW up2 AS SELECT user_id, title FROM user_posts")
    assert verdicts(schema, "SELECT user_id, title FROM up2") == [(False, "ViewColumn"), (True, "OuterJoin")]


def test_view_computed_column(schema: str) -> None:
    execute(schema, "CREATE VIEW vc AS SELECT id, upper(name) AS shout, name FROM users")
    assert verdicts(schema, "SELECT id, shout, name FROM vc") == [
        (False, "ViewColumn"),
        (True, "ForeignOrView"),
        (False, "ViewColumn"),
    ]


def test_view_nullable_source_column_stays_nullable(schema: str) -> None:
    execute(schema, "CREATE VIEW ve AS SELECT id, email FROM users")
    assert verdicts(schema, "SELECT id, email FROM ve") == [(False, "ViewColumn"), (True, "ForeignOrView")]


def test_view_column_on_the_outer_side_of_the_query_join_is_nullable(schema: str) -> None:
    sql = "SELECT v.name FROM posts p LEFT JOIN user_posts v ON v.post_id = p.id"
    assert verdicts(schema, sql) == [(True, "OuterJoin")]


def test_view_over_a_table_with_a_dropped_column(schema: str) -> None:
    execute(
        schema,
        "CREATE TABLE dropme (a int NOT NULL, gone int, b int, c int NOT NULL)",
        "ALTER TABLE dropme DROP COLUMN gone",
        "CREATE VIEW dv AS SELECT a, b, c FROM dropme",
    )
    # the table's attnum gap must not shift which definition position a view column maps to
    assert verdicts(schema, "SELECT a, b, c FROM dv") == [
        (False, "ViewColumn"),
        (True, "ForeignOrView"),
        (False, "ViewColumn"),
    ]


def test_view_in_other_schema_resolves_its_own_table(schema: str) -> None:
    other = f"o_{secrets.token_hex(4)}"
    execute(
        schema,
        f"CREATE SCHEMA {other}",
        # a `users` in the view's schema whose id is nullable, while the checker's own `users` has a NOT NULL id
        f"CREATE TABLE {other}.users (id int, name text)",
        f"CREATE VIEW {other}.v AS SELECT id, name FROM {other}.users",  # ruff: ignore[hardcoded-sql-expression]
        # the other way round: the view's table is NOT NULL, while the checker's `strict` is nullable
        f"CREATE TABLE {other}.strict (id int NOT NULL)",
        f"CREATE VIEW {other}.sv AS SELECT id FROM {other}.strict",  # ruff: ignore[hardcoded-sql-expression]
        "CREATE TABLE strict (id int)",
    )
    try:
        assert verdicts(schema, f"SELECT id FROM {other}.v") == [(True, "ForeignOrView")]  # ruff: ignore[hardcoded-sql-expression]
        assert verdicts(schema, f"SELECT id FROM {other}.sv") == [(False, "ViewColumn")]  # ruff: ignore[hardcoded-sql-expression]
        # an unqualified name in the definition, bound when the view was created with its own schema first on the path
        other_first = make_conninfo(schema, options=f"-c search_path={other}")
        assert verdicts(other_first, f"SELECT id FROM {other}.sv") == [(False, "ViewColumn")]  # ruff: ignore[hardcoded-sql-expression]
    finally:
        execute(schema, f"DROP SCHEMA {other} CASCADE")


def test_view_with_an_instead_rule_is_nullable(schema: str) -> None:
    execute(
        schema,
        "CREATE VIEW rv AS SELECT id, name FROM users",
        "CREATE RULE rv_ins AS ON INSERT TO rv DO INSTEAD NOTHING",
    )
    assert verdicts(schema, "SELECT id FROM rv") == [(True, "ForeignOrView")]


def test_security_barrier_and_check_option_views_are_analysed(schema: str) -> None:
    execute(
        schema,
        "CREATE VIEW sb WITH (security_barrier) AS SELECT id FROM users",
        "CREATE VIEW co AS SELECT id FROM users WHERE id > 0 WITH CHECK OPTION",
    )
    assert verdicts(schema, "SELECT id FROM sb") == [(False, "ViewColumn")]
    assert verdicts(schema, "SELECT id FROM co") == [(False, "ViewColumn")]


def test_view_over_unreadable_tables_is_nullable(schema: str) -> None:
    role = f"rowx_r_{secrets.token_hex(4)}"
    execute(
        schema,
        f"CREATE ROLE {role} LOGIN PASSWORD 'x'",
        "CREATE VIEW si AS SELECT id FROM users",
        "ALTER VIEW si SET (security_invoker = true)",
        "CREATE VIEW so AS SELECT id FROM users",
    )
    try:
        # the superuser can read `users`, so the invoker view is analysed
        assert verdicts(schema, "SELECT id FROM si") == [(False, "ViewColumn")]
        dsn = make_conninfo(schema, user=role, password="x")  # ruff: ignore[hardcoded-password-func-arg]
        schema_name = str(conninfo_to_dict(schema)["options"]).rsplit("=", 1)[1]
        execute(
            schema,
            f"GRANT USAGE ON SCHEMA {schema_name} TO {role}",
            f"GRANT SELECT ON si, so TO {role}",
        )
        # the role reads the views but not `users`, so neither definition can be planned as that role
        assert verdicts(dsn, "SELECT id FROM si") == [(True, "ForeignOrView")]
        assert verdicts(dsn, "SELECT id FROM so") == [(True, "ForeignOrView")]
    finally:
        execute(schema, "DROP VIEW si, so")
        execute(schema, f"DROP OWNED BY {role}", f"DROP ROLE {role}")


def test_view_depth_limit_falls_back(schema: str) -> None:
    execute(schema, "CREATE VIEW d0 AS SELECT id FROM users")
    for i in range(1, 10):
        execute(schema, f"CREATE VIEW d{i} AS SELECT id FROM d{i - 1}")  # ruff: ignore[hardcoded-sql-expression]
    assert verdicts(schema, "SELECT id FROM d7") == [(False, "ViewColumn")]
    # a chain deeper than 8 views is not followed to the table
    assert verdicts(schema, "SELECT id FROM d9") == [(True, "ForeignOrView")]


def test_view_resolution_leaves_no_transaction_or_search_path_behind(schema: str) -> None:
    async def body(conn) -> list[tuple[bool, str]]:
        await describe(conn, "SELECT user_id FROM user_posts")
        d = await describe(conn, "SELECT id, name FROM users")
        return [(c.nullable, c.reason) for c in d.columns]

    assert run_checker(schema, body) == [(False, "NotNullColumn"), (False, "NotNullColumn")]


def test_foreign_table_column(schema: str) -> None:
    assert verdicts(schema, "SELECT id, name FROM foreign_users") == [
        (True, "ForeignOrView"),
        (True, "ForeignOrView"),
    ]


def test_duplicate_origin_columns(schema: str) -> None:
    assert verdicts(schema, "SELECT id, id AS again FROM users") == [(False, "NotNullColumn")] * 2


def test_one_catalog_round_trip(schema: str) -> None:
    sql = (
        "SELECT u.id, u.name, u.email, p.id, p.user_id, p.title, o.id, o.amount, o.note, 1 AS one "
        "FROM users u, posts p, orders o"
    )

    async def body(conn) -> int:
        before = _catalog_queries()
        d = await describe(conn, sql)
        assert len(d.columns) == 10
        return _catalog_queries() - before

    assert run_checker(schema, body) == 1


def test_no_catalog_round_trip_without_origins(schema: str) -> None:
    async def body(conn) -> int:
        before = _catalog_queries()
        await describe(conn, "SELECT 1")
        return _catalog_queries() - before

    assert run_checker(schema, body) == 0


NO_INHERIT: Final[tuple[str, ...]] = (
    "CREATE TABLE lone (id integer, CONSTRAINT lone_id NOT NULL id NO INHERIT)",
    "CREATE TABLE heir_parent (id integer, CONSTRAINT heir_id NOT NULL id NO INHERIT)",
    "CREATE TABLE heir () INHERITS (heir_parent)",
    "INSERT INTO heir VALUES (NULL)",
    "CREATE TABLE kept_parent (id integer NOT NULL)",
    "CREATE TABLE kept () INHERITS (kept_parent)",
    # every child declares its own constraint
    "CREATE TABLE own_parent (id integer NOT NULL NO INHERIT)",
    "CREATE TABLE own_child (id integer NOT NULL) INHERITS (own_parent)",
    "CREATE TABLE ranged (id integer NOT NULL) PARTITION BY LIST (id)",
    "CREATE TABLE ranged_1 PARTITION OF ranged FOR VALUES IN (1)",
)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM heir_parent",
        "SELECT h.id FROM heir_parent h ORDER BY 1",
        "SELECT id FROM heir_parent UNION ALL SELECT id FROM users",
        "UPDATE heir_parent SET id = id RETURNING id",
    ],
)
def test_no_inherit_is_not_trusted_over_children_rows(schema: str, sql: str) -> None:
    execute(schema, *NO_INHERIT)
    assert all(nullable for nullable, _ in verdicts(schema, sql))


def test_no_inherit_through_a_view_is_nullable(schema: str) -> None:
    execute(schema, *NO_INHERIT, "CREATE VIEW heirs AS SELECT id FROM heir_parent")
    assert verdicts(schema, "SELECT id FROM heirs") == [(True, "ForeignOrView")]


@pytest.mark.parametrize("table", ["lone", "kept_parent", "kept", "own_parent", "own_child", "ranged", "ranged_1"])
def test_inherited_and_childless_not_null_is_kept(schema: str, table: str) -> None:
    execute(schema, *NO_INHERIT)
    assert verdicts(schema, f"SELECT id FROM {table}") == [(False, "NotNullColumn")]  # ruff: ignore[hardcoded-sql-expression]


def test_no_inherit_is_checked_through_every_level(schema: str) -> None:
    execute(
        schema,
        "CREATE TABLE deep_top (id integer, CONSTRAINT deep_id NOT NULL id NO INHERIT)",
        # the middle table holds the constraint itself, and the one below it does not
        "CREATE TABLE deep_middle (id integer NOT NULL NO INHERIT) INHERITS (deep_top)",
        "CREATE TABLE deep_bottom () INHERITS (deep_middle)",
        "INSERT INTO deep_bottom VALUES (NULL)",
    )
    assert verdicts(schema, "SELECT id FROM deep_top") == [(True, "NullableColumn")]
    assert verdicts(schema, "SELECT id FROM deep_middle") == [(True, "NullableColumn")]


def test_foreign_child_is_not_held_to_not_null(schema: str) -> None:
    # a foreign data wrapper is not part of a schema, so it takes a name of its own and is dropped here
    wrapper = f"w_{secrets.token_hex(8)}"
    execute(
        schema,
        "CREATE TABLE local_parent (id integer NOT NULL)",
        f"CREATE FOREIGN DATA WRAPPER {wrapper}",
        f"CREATE SERVER {wrapper} FOREIGN DATA WRAPPER {wrapper}",
    )
    try:
        assert verdicts(schema, "SELECT id FROM local_parent") == [(False, "NotNullColumn")]
        execute(schema, f"CREATE FOREIGN TABLE remote_child () INHERITS (local_parent) SERVER {wrapper}")
        assert verdicts(schema, "SELECT id FROM local_parent") == [(True, "NullableColumn")]
    finally:
        execute(schema, f"DROP FOREIGN DATA WRAPPER {wrapper} CASCADE")


TRIGGER_VIEW: Final[tuple[str, ...]] = (
    "CREATE TABLE held (id integer NOT NULL)",
    "INSERT INTO held VALUES (1)",
    "CREATE VIEW fired AS SELECT id FROM held",
    "CREATE VIEW over_fired AS SELECT id FROM fired",
    "CREATE FUNCTION blank() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.id := NULL; RETURN NEW; END $$",
    "CREATE TRIGGER blank INSTEAD OF INSERT OR UPDATE ON fired FOR EACH ROW EXECUTE FUNCTION blank()",
    "CREATE FUNCTION skip_delete() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN OLD; END $$",
    "CREATE TRIGGER skip_delete INSTEAD OF DELETE ON fired FOR EACH ROW EXECUTE FUNCTION skip_delete()",
)


MERGE_FIRED: Final[str] = (
    "MERGE INTO fired f USING (VALUES (2)) AS s(k) ON f.id = s.k "
    "WHEN NOT MATCHED THEN INSERT VALUES (s.k) RETURNING f.id"
)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO fired VALUES (1) RETURNING id",
        "INSERT INTO fired VALUES ($1) RETURNING new.id",
        "UPDATE fired SET id = 2 RETURNING id",
        "INSERT INTO over_fired VALUES (1) RETURNING id",
        "UPDATE over_fired SET id = 2 RETURNING id",
        "WITH w AS (INSERT INTO fired VALUES (1) RETURNING id) SELECT id FROM w",
        MERGE_FIRED,
    ],
)
def test_instead_of_trigger_returning_is_nullable(schema: str, sql: str) -> None:
    execute(schema, *TRIGGER_VIEW)
    assert [nullable for nullable, _ in verdicts(schema, sql)] == [True]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM fired",
        "SELECT id FROM over_fired",
        "DELETE FROM fired RETURNING id",
        "DELETE FROM over_fired RETURNING id",
    ],
)
def test_reads_of_a_trigger_view_keep_the_view_verdict(schema: str, sql: str) -> None:
    execute(schema, *TRIGGER_VIEW)
    assert verdicts(schema, sql) == [(False, "ViewColumn")]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO plain VALUES (1) RETURNING id",
        "UPDATE plain SET id = 2 RETURNING id",
        "DELETE FROM plain RETURNING id",
    ],
)
def test_auto_updatable_view_returning_stays_not_null(schema: str, sql: str) -> None:
    execute(schema, "CREATE TABLE held (id integer NOT NULL)", "CREATE VIEW plain AS SELECT id FROM held")
    assert verdicts(schema, sql) == [(False, "ViewColumn")]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO held VALUES (1) RETURNING id",
        "UPDATE held SET id = 2 RETURNING id",
        "DELETE FROM held RETURNING id",
    ],
)
def test_row_trigger_on_a_table_keeps_not_null(schema: str, sql: str) -> None:
    execute(
        schema,
        "CREATE TABLE held (id integer NOT NULL)",
        "CREATE FUNCTION blank() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.id := NULL; RETURN NEW; END $$",
        "CREATE TRIGGER blank BEFORE INSERT OR UPDATE ON held FOR EACH ROW EXECUTE FUNCTION blank()",
    )
    assert verdicts(schema, sql) == [(False, "NotNullColumn")]


RULED: Final[tuple[str, ...]] = (
    "CREATE TABLE ruled (id integer NOT NULL)",
    "CREATE TABLE spill (x integer)",
    "CREATE RULE divert AS ON INSERT TO ruled DO INSTEAD INSERT INTO spill VALUES (NULL) RETURNING spill.x",
)


def test_instead_rule_returning_is_nullable(schema: str) -> None:
    execute(schema, *RULED)
    assert verdicts(schema, "INSERT INTO ruled VALUES (1) RETURNING id") == [(True, "NullableColumn")]


def test_instead_rule_is_followed_through_a_view(schema: str) -> None:
    execute(schema, *RULED, "CREATE VIEW over_ruled AS SELECT id FROM ruled")
    assert verdicts(schema, "INSERT INTO over_ruled VALUES (1) RETURNING id") == [(True, "NullableColumn")]
    assert verdicts(schema, "SELECT id FROM over_ruled") == [(False, "ViewColumn")]


def test_instead_rule_leaves_reads_not_null(schema: str) -> None:
    execute(schema, *RULED)
    assert verdicts(schema, "SELECT id FROM ruled") == [(False, "NotNullColumn")]


# `renamed` has a nullable column, so its NOT NULL `id` is only proven by name while nothing renames its columns
RENAMED: Final[tuple[str, ...]] = (
    "CREATE TABLE renamed (n integer, id integer NOT NULL)",
    "INSERT INTO renamed VALUES (NULL, 1)",
    "CREATE TABLE spare (id integer NOT NULL, note text)",
    "INSERT INTO spare VALUES (2, 'x')",
)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM renamed a(id, n) UNION ALL SELECT id FROM renamed",
        "SELECT id FROM renamed UNION ALL SELECT id FROM renamed AS a(id, n)",
        'SELECT id FROM "renamed" /* x */ a (id, n) UNION SELECT id FROM spare',
        "SELECT id FROM ONLY renamed a(id, n) UNION ALL SELECT id FROM spare",
        "SELECT j.id FROM (renamed CROSS JOIN spare) AS j(id, a, b, c) UNION ALL SELECT id FROM spare",
    ],
)
def test_renamed_column_under_a_set_operation_is_nullable(schema: str, sql: str) -> None:
    execute(schema, *RENAMED)
    with psycopg.connect(schema) as conn:
        assert (None,) in conn.execute(sql.encode()).fetchall()
    assert [nullable for nullable, _ in verdicts(schema, sql)] == [True]


SWAPPED_STRING: Final[str] = (
    "CREATE FUNCTION swapped() RETURNS SETOF integer LANGUAGE sql STABLE AS 'SELECT id FROM renamed a(id, n)'"
)
SWAPPED_ATOMIC: Final[str] = (
    "CREATE FUNCTION swapped() RETURNS SETOF integer LANGUAGE sql STABLE "
    "BEGIN ATOMIC SELECT id FROM renamed a(id, n); END"
)


@pytest.mark.parametrize(
    ("setup", "sql"),
    [
        (
            ("CREATE VIEW swapped AS SELECT id FROM renamed a(id, n)",),
            "SELECT id FROM swapped UNION ALL SELECT id FROM spare",
        ),
        (
            (
                "CREATE VIEW swapped AS SELECT id FROM renamed a(id, n)",
                "CREATE VIEW over_swapped AS SELECT id FROM swapped",
            ),
            "SELECT id FROM over_swapped UNION ALL SELECT id FROM spare",
        ),
        (
            (SWAPPED_STRING,),
            "SELECT * FROM swapped() UNION ALL SELECT id FROM spare",
        ),
        (
            (SWAPPED_ATOMIC,),
            "SELECT * FROM swapped() UNION ALL SELECT id FROM spare",
        ),
    ],
    ids=["view", "view_over_view", "string_function", "atomic_function"],
)
def test_column_renamed_behind_the_statement_is_nullable(schema: str, setup: tuple[str, ...], sql: str) -> None:
    execute(schema, *RENAMED, *setup)
    assert [nullable for nullable, _ in verdicts(schema, sql)] == [True]


def test_parent_column_list_renames_a_child_scan(schema: str) -> None:
    execute(
        schema,
        "CREATE TABLE lineage (n integer, id integer NOT NULL)",
        "CREATE TABLE lineage_child () INHERITS (lineage)",
        "INSERT INTO lineage_child VALUES (NULL, 1)",
    )
    sql = "SELECT id FROM lineage a(id, n) UNION ALL SELECT id FROM users"
    assert [nullable for nullable, _ in verdicts(schema, sql)] == [True]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM renamed UNION ALL SELECT id FROM spare",
        "SELECT a.id FROM renamed a WHERE (a.id > 0) UNION SELECT s.id FROM spare AS s",
        "SELECT id FROM renamed EXCEPT SELECT id FROM spare",
        # every column of `solid` is NOT NULL, so no rename of it can matter
        "SELECT id FROM solid a(id, k) UNION ALL SELECT id FROM spare",
    ],
)
def test_set_operation_over_unrenamed_tables_stays_not_null(schema: str, sql: str) -> None:
    execute(
        schema,
        *RENAMED,
        "CREATE TABLE solid (id integer NOT NULL, k integer NOT NULL)",
        # a rename of a table the statement does not read says nothing about the ones it does
        "CREATE VIEW elsewhere AS SELECT id FROM users u(id)",
    )
    assert verdicts(schema, sql) == [(False, "SetOperation")]
