from typing import Final, LiteralString

import psycopg
import pytest
from rowx_postgres.__tests__.integration.describe.test_base import run_describe

pytestmark = [pytest.mark.db]

SETUP: Final[LiteralString] = """
CREATE TABLE nums (id integer PRIMARY KEY, n integer, amount numeric, tag text, paid money, day date);
CREATE TABLE parted (k integer NOT NULL, e text) PARTITION BY LIST (k);
CREATE TABLE parted_1 PARTITION OF parted FOR VALUES IN (1);
CREATE TABLE parted_2 PARTITION OF parted FOR VALUES IN (2);
ALTER TABLE parted_1 ALTER e SET NOT NULL;
CREATE TABLE base_table (id integer NOT NULL, e text);
CREATE TABLE child_table () INHERITS (base_table);
CREATE TABLE guarded (id integer NOT NULL, e text);
ALTER TABLE guarded ENABLE ROW LEVEL SECURITY;
CREATE POLICY guarded_e ON guarded USING (e IS NOT NULL);
CREATE VIEW filtered_users AS SELECT id, name, email FROM users WHERE email IS NOT NULL;
CREATE VIEW filtered_twice AS SELECT email FROM filtered_users;
CREATE VIEW filtered_nums AS SELECT id, n + 1 AS next, n FROM nums WHERE n > 0;
CREATE DOMAIN small_int AS integer;
CREATE TABLE domains (d small_int NOT NULL);
"""

SCAN: Final[tuple[bool, str]] = (False, "ScanFilterNotNull")
EXPR: Final[tuple[bool, str]] = (False, "ComputedExpr")
USERS: Final[str] = "SELECT email FROM users WHERE "


def verdicts(dsn: str, sql: str) -> list[tuple[bool, str]]:
    return [(c.nullable, c.reason) for c in run_describe(dsn, sql).columns]


def setup(dsn: str, *statements: LiteralString) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for statement in (SETUP, *statements):
            conn.execute(statement)


@pytest.mark.parametrize(
    "sql",
    [
        f"{USERS}email IS NOT NULL",
        f"{USERS}email IS NOT NULL AND id > 0",
        f"{USERS}email = $1",
        f"{USERS}email <> $1",
        f"{USERS}email > 'a'",
        f"{USERS}email >= 'a'",
        f"{USERS}email < 'a'",
        f"{USERS}email <= 'a'",
        f"{USERS}'a' < email",
        f"{USERS}email = 'a AND b'",
        f"{USERS}email BETWEEN 'a' AND 'b'",
        f"{USERS}email IS NOT NULL ORDER BY name LIMIT 2",
        "SELECT DISTINCT email FROM users WHERE email IS NOT NULL",
        "SELECT email FROM users WHERE email IS NOT NULL GROUP BY email",
        "SELECT email FROM users GROUP BY email HAVING email IS NOT NULL",
        "SELECT u.email FROM users u JOIN posts p ON p.user_id = u.id WHERE u.email IS NOT NULL",
        "SELECT u.email FROM users u LEFT JOIN posts p ON p.user_id = u.id WHERE u.email IS NOT NULL",
        "SELECT u.email FROM posts p RIGHT JOIN users u ON p.user_id = u.id WHERE u.email IS NOT NULL",
        "SELECT u.email FROM users u WHERE u.email = $1 AND EXISTS (SELECT 1 FROM posts p WHERE p.user_id = u.id)",
        "SELECT u.email FROM users u WHERE u.email = $1 AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.user_id = u.id)",
        "SELECT x.email FROM (SELECT email FROM users WHERE email IS NOT NULL) x",
        "WITH c AS (SELECT email FROM users WHERE email IS NOT NULL) SELECT email FROM c",
    ],
)
def test_scan_condition_narrows(schema: str, sql: str) -> None:
    assert verdicts(schema, sql) == [SCAN]


def test_join_narrows_both_sides(schema: str) -> None:
    sql = (
        "SELECT u.email, o.note FROM users u JOIN orders o ON o.user_id = u.id "
        "WHERE u.email IS NOT NULL AND o.note = $1"
    )
    assert verdicts(schema, sql) == [SCAN, SCAN]


@pytest.mark.parametrize(
    "sql",
    [
        f"{USERS}email IS NOT NULL OR id > 0",
        f"{USERS}NOT (email IS NOT NULL)",
        f"{USERS}NOT (email = 'a' AND id > 0)",
        f"{USERS}email IS NULL",
        f"{USERS}email IS DISTINCT FROM 'a'",
        f"{USERS}email IN ('a', 'b')",
        f"{USERS}email = ALL ($1::text[])",
        f"{USERS}upper(email) = 'A'",
        f"{USERS}email = name",
        f"{USERS}email LIKE 'a%'",
        # a custom plan could fold the parameter away, so describe forces the generic one
        f"{USERS}email = $1 OR $1 IS NULL",
        f"{USERS}COALESCE(email, '') = ''",
        f"{USERS}email IS NOT NULL FOR UPDATE",
    ],
)
def test_other_conditions_do_not_narrow(schema: str, sql: str) -> None:
    assert verdicts(schema, sql) == [(True, "NullableColumn")]


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        (
            "SELECT o.note FROM users u LEFT JOIN (SELECT * FROM orders WHERE note IS NOT NULL) o ON o.user_id = u.id",
            "OuterJoin",
        ),
        ("SELECT o.note FROM users u LEFT JOIN orders o ON o.user_id = u.id AND o.note IS NOT NULL", "OuterJoin"),
        ("SELECT email FROM users WHERE email IS NOT NULL GROUP BY ROLLUP (email)", "GroupingSets"),
        ("SELECT email FROM users WHERE email IS NOT NULL GROUP BY GROUPING SETS ((email), ())", "GroupingSets"),
        ("SELECT max(email) FROM users WHERE email IS NOT NULL", "Computed"),
        ("SELECT (SELECT email FROM users WHERE email IS NOT NULL LIMIT 1)", "Computed"),
        ("SELECT email FROM users WHERE email IS NOT NULL UNION ALL SELECT email FROM users", "Computed"),
        (
            (
                "SELECT email FROM users WHERE email IS NOT NULL "
                "UNION ALL SELECT email FROM users WHERE email IS NOT NULL"
            ),
            "Computed",
        ),
        ("SELECT email, generate_series(1, 2) FROM users WHERE email IS NOT NULL", "NullableColumn"),
        (
            "WITH c AS MATERIALIZED (SELECT email FROM users) SELECT email FROM c WHERE email IS NOT NULL",
            "NullableColumn",
        ),
        (
            "WITH c AS MATERIALIZED (SELECT email FROM users WHERE email IS NOT NULL) SELECT email FROM c",
            "NullableColumn",
        ),
        ("SELECT e FROM parted WHERE e IS NOT NULL", "NullableColumn"),
        ("SELECT e FROM parted WHERE k = 2 AND e IS NOT NULL", "NullableColumn"),
        ("SELECT e FROM base_table WHERE e IS NOT NULL", "NullableColumn"),
        ("SELECT e FROM guarded WHERE e IS NOT NULL", "NullableColumn"),
        ("SELECT e FROM guarded", "NullableColumn"),
    ],
)
def test_condition_on_other_rows_does_not_narrow(schema: str, sql: str, reason: str) -> None:
    setup(schema)
    assert verdicts(schema, sql)[0] == (True, reason)


def test_only_and_a_partition_are_single_relations(schema: str) -> None:
    setup(schema)
    assert verdicts(schema, "SELECT e FROM ONLY base_table WHERE e IS NOT NULL") == [SCAN]
    assert verdicts(schema, "SELECT e FROM parted_2 WHERE e IS NOT NULL") == [SCAN]


# the filter sees the old row and RETURNING gives the new one
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE users SET email = NULL WHERE email IS NOT NULL RETURNING email",
        "INSERT INTO users (name, email) SELECT name, NULL FROM users WHERE email IS NOT NULL RETURNING email",
        "DELETE FROM users WHERE email IS NOT NULL RETURNING email",
        "WITH u AS (UPDATE users SET email = NULL WHERE email IS NOT NULL RETURNING email) SELECT email FROM u",
        (
            "MERGE INTO users u USING (SELECT id FROM users WHERE email IS NOT NULL) s ON u.id = s.id "
            "WHEN MATCHED THEN UPDATE SET email = NULL RETURNING u.email"
        ),
        "UPDATE filtered_users SET email = NULL RETURNING email",
        "UPDATE filtered_twice SET email = NULL RETURNING email",
        "INSERT INTO filtered_users (name, email) VALUES ('a', NULL) RETURNING email",
        "WITH u AS (UPDATE filtered_users SET email = NULL RETURNING email) SELECT email FROM u",
    ],
)
def test_written_rows_are_not_narrowed_by_conditions(schema: str, sql: str) -> None:
    setup(schema)
    assert verdicts(schema, sql)[0][0]


@pytest.mark.parametrize("view", ["filtered_users", "filtered_twice"])
def test_view_condition_narrows_a_read(schema: str, view: str) -> None:
    setup(schema)
    sql = f"SELECT email FROM {view}"  # ruff: ignore[hardcoded-sql-expression]
    assert verdicts(schema, sql) == [(False, "ViewColumn")]


def test_view_arithmetic_over_a_condition(schema: str) -> None:
    setup(schema)
    assert verdicts(schema, "SELECT next, n FROM filtered_nums") == [(False, "ViewColumn")] * 2
    assert verdicts(schema, "UPDATE filtered_nums SET n = NULL RETURNING next, n") == [(True, "ForeignOrView")] * 2


# every operator of the name has to be strict, whichever schema holds it and whatever the path says
def test_non_strict_operator_disables_its_name(private_schema: str) -> None:
    setup(
        private_schema,
        "CREATE FUNCTION mood_is(mood, integer) RETURNS boolean LANGUAGE sql CALLED ON NULL INPUT AS 'SELECT true'",
    )
    with psycopg.connect(private_schema, autocommit=True) as conn:
        conn.execute("CREATE OPERATOR < (LEFTARG = mood, RIGHTARG = integer, FUNCTION = mood_is)")
    assert verdicts(private_schema, f"{USERS}email < 'a'") == [(True, "NullableColumn")]
    assert verdicts(private_schema, f"{USERS}email > 'a'") == [SCAN]


def test_implicit_cast_does_not_narrow(private_schema: str) -> None:
    setup(
        private_schema,
        "CREATE TYPE flag AS ENUM ('on')",
        "CREATE TABLE flags (f flag)",
        (
            "CREATE FUNCTION flag_int(flag) RETURNS integer LANGUAGE plpgsql "
            "AS 'BEGIN RETURN COALESCE(length($1::text), 0); END'"
        ),
        "CREATE CAST (flag AS integer) WITH FUNCTION flag_int(flag) AS IMPLICIT",
        "INSERT INTO flags VALUES (NULL)",
    )
    assert verdicts(private_schema, "SELECT f FROM flags WHERE f = 0") == [(True, "NullableColumn")]


def test_domain_parameter_does_not_narrow(schema: str) -> None:
    setup(schema)
    assert verdicts(schema, "SELECT n FROM nums WHERE n > $1::small_int") == [(True, "NullableColumn")]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id + 1, id - 1, id * id, id / 2, id % 2 FROM users",
        "SELECT (id + 1) * id, id - (-1), (id + 1)::numeric + 1.5 FROM users",
        "SELECT n + 1, n * n FROM nums WHERE n > 0",
        "SELECT n + 1 FROM nums WHERE n IS NOT NULL",
        "SELECT u.id + p.id FROM users u JOIN posts p ON p.user_id = u.id",
        "SELECT u.id + 1 FROM users u LEFT JOIN posts p ON p.user_id = u.id",
        "SELECT o.amount * 2::numeric, o.user_id + o.id FROM orders o",
        "SELECT id + 1 FROM users GROUP BY id ORDER BY id",
        "SELECT count(*) + 1, count(n) * 2 FROM nums",
    ],
)
def test_arithmetic_over_proven_values(schema: str, sql: str) -> None:
    setup(schema)
    got = verdicts(schema, sql)
    assert got == [EXPR] * len(got)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT n + 1 FROM nums",
        # `nums` has a nullable number and date, so its NOT NULL columns prove nothing by name
        "SELECT id + 1 FROM nums",
        # a column that needs a cast
        "SELECT id + 1.5 FROM users",
        "SELECT id::bigint * 2 FROM users",
        "SELECT id + n FROM nums",
        "SELECT id + $1 FROM nums",
        "SELECT id + NULL FROM nums",
        "SELECT abs(id) + 1 FROM nums",
        "SELECT COALESCE(n, 0) + 1 FROM nums",
        "SELECT sum(id) + 1 FROM nums",
        "SELECT max(n) + 1 FROM nums WHERE n IS NOT NULL",
        "SELECT paid + paid FROM nums WHERE paid IS NOT NULL",
        "SELECT day + 1 FROM nums WHERE day IS NOT NULL",
        "SELECT name || tag FROM users, nums WHERE tag IS NOT NULL",
        "SELECT d + 1 FROM domains",
        "SELECT p.id + 1 FROM users u LEFT JOIN posts p ON p.user_id = u.id",
        "SELECT s.y + 1 FROM users u LEFT JOIN (SELECT 5 AS y, user_id FROM posts) s ON s.user_id = u.id",
        "SELECT n + 1 FROM nums WHERE n > 0 OR id > 0",
        "SELECT id + 1 FROM users GROUP BY ROLLUP (id)",
        "SELECT id + 1 FROM users UNION ALL SELECT NULL::integer",
        "SELECT k + 1 FROM parted",
        "SELECT id + 1 FROM base_table",
        "SELECT id + 1 FROM guarded",
        "UPDATE nums SET n = NULL WHERE n > 0 RETURNING n + 1",
        "INSERT INTO nums (id) VALUES (1) RETURNING n + 1",
        "WITH c AS MATERIALIZED (SELECT id FROM users) SELECT id + 1 FROM c",
        "SELECT (SELECT id FROM users LIMIT 1) + 1",
    ],
)
def test_arithmetic_stays_nullable_when_unproven(schema: str, sql: str) -> None:
    setup(schema)
    assert verdicts(schema, sql)[0][0]


@pytest.mark.parametrize(
    ("arguments", "result"),
    [("mood, integer", "integer"), ("anyelement, anyelement", "bigint"), ("mood, mood", "numeric")],
)
def test_user_operator_returning_a_number_disables_its_name(private_schema: str, arguments: str, result: str) -> None:
    setup(private_schema)
    left, right = arguments.split(", ")
    with psycopg.connect(private_schema, autocommit=True) as conn:
        conn.execute(
            f"CREATE FUNCTION odd_math({arguments}) RETURNS {result} LANGUAGE sql STRICT AS 'SELECT 1'".encode()
        )
        conn.execute(f"CREATE OPERATOR + (LEFTARG = {left}, RIGHTARG = {right}, FUNCTION = odd_math)".encode())
    assert verdicts(private_schema, "SELECT id + 2 FROM users")[0][0]
    assert verdicts(private_schema, "SELECT id * 2 FROM users") == [EXPR]


# an operation inside another one may use it, and the type of an inner operation is not known
@pytest.mark.parametrize(
    "sql",
    ["SELECT (id + 1)::numeric + 1 FROM users", "SELECT (id + 1)::integer * 2 FROM users", "SELECT id + 1 FROM users"],
)
def test_user_operator_on_numbers_disables_its_name(private_schema: str, sql: LiteralString) -> None:
    setup(
        private_schema,
        # plpgsql is not inlined, so the plan prints the operator
        "CREATE FUNCTION lost(integer, integer) RETURNS text LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'",
        "CREATE OPERATOR + (LEFTARG = integer, RIGHTARG = integer, FUNCTION = lost)",
    )
    with psycopg.connect(private_schema, autocommit=True) as conn:
        path = conn.execute("SELECT current_schema()").fetchone()
        assert path is not None
    dsn = private_schema.replace(path[0], f"{path[0]},pg_catalog")
    assert run_describe(dsn, sql).columns[0].nullable
    with psycopg.connect(dsn) as conn:
        assert None in [row[0] for row in conn.execute(sql)]


# a renamed column hides the type of the operation, so the cast may be the user's, which can lose the value
def test_user_cast_to_a_number_disables_casts_of_arithmetic(private_schema: str) -> None:
    setup(
        private_schema,
        "CREATE TABLE dated (id integer NOT NULL, day date NOT NULL)",
        "INSERT INTO dated VALUES (1, '2026-01-01')",
        "CREATE FUNCTION no_number(date) RETURNS numeric LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'",
    )
    sql: LiteralString = "SELECT (id + 1)::numeric + 1 FROM users"
    assert verdicts(private_schema, sql) == [EXPR]
    with psycopg.connect(private_schema, autocommit=True) as conn:
        conn.execute("CREATE CAST (date AS numeric) WITH FUNCTION no_number(date)")
    renamed: LiteralString = "SELECT (id + 1)::numeric + 1 FROM dated AS a(day, id)"
    assert verdicts(private_schema, renamed)[0][0]
    assert verdicts(private_schema, sql)[0][0]
    assert verdicts(private_schema, "SELECT id + 1 FROM users") == [EXPR]
    with psycopg.connect(private_schema) as conn:
        assert conn.execute(renamed).fetchall() == [(None,)]


# a renamed column hides that the inner operation is on a date, which the user's operator can lose
def test_user_operator_disables_its_name_inside_another_operation(private_schema: str) -> None:
    setup(
        private_schema,
        "CREATE TABLE dated (id integer NOT NULL, day date NOT NULL)",
        "INSERT INTO dated VALUES (1, '2026-01-01')",
        "CREATE FUNCTION no_date(date, integer) RETURNS date LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'",
        "CREATE OPERATOR + (LEFTARG = date, RIGHTARG = integer, FUNCTION = no_date)",
    )
    with psycopg.connect(private_schema) as conn:
        path = conn.execute("SELECT current_schema()").fetchone()
        assert path is not None
    dsn = private_schema.replace(path[0], f"{path[0]},pg_catalog")
    renamed: LiteralString = "SELECT (id + 1) - id FROM dated AS a(day, id)"
    assert verdicts(dsn, renamed)[0][0]
    assert verdicts(dsn, "SELECT (id + 1) * 2 FROM users")[0][0]
    assert verdicts(dsn, "SELECT id + 1, (id * 2) - 1 FROM users") == [EXPR] * 2
    with psycopg.connect(dsn) as conn:
        assert conn.execute(renamed).fetchall() == [(None,)]


# an operator that cannot return a number, such as `hstore - text`, changes nothing
def test_user_operator_returning_something_else_is_ignored(private_schema: str) -> None:
    setup(private_schema, "CREATE FUNCTION mood_math(mood, integer) RETURNS mood LANGUAGE sql STRICT AS 'SELECT $1'")
    with psycopg.connect(private_schema, autocommit=True) as conn:
        conn.execute("CREATE OPERATOR + (LEFTARG = mood, RIGHTARG = integer, FUNCTION = mood_math)")
    assert verdicts(private_schema, "SELECT id + 2, id - 2 FROM users") == [EXPR] * 2


# the plan prints the names of a column alias list, which the statement, a view or an inlined function may hold
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id + 1 FROM renamed AS a(n, id)",
        "SELECT next FROM renamed_view",
        "SELECT next FROM renamed_function()",
        "SELECT id + 1 FROM renamed AS a(n, id) WHERE n IS NOT NULL",
        "SELECT n FROM renamed AS a(n, id) WHERE id IS NOT NULL",
    ],
)
def test_renamed_columns_are_not_read_from_the_catalog(schema: str, sql: str) -> None:
    setup(
        schema,
        "CREATE TABLE renamed (id integer NOT NULL, n integer)",
        "INSERT INTO renamed VALUES (1, NULL)",
        "CREATE VIEW renamed_view AS SELECT id + 1 AS next FROM renamed AS a(n, id)",
        (
            "CREATE FUNCTION renamed_function() RETURNS TABLE (next integer) LANGUAGE sql STABLE "
            "AS 'SELECT id + 1 FROM renamed AS a(n, id)'"
        ),
    )
    got = verdicts(schema, sql)
    with psycopg.connect(schema) as conn:
        rows = conn.execute(sql.encode()).fetchall()
    # whatever is claimed holds for the rows
    assert all(nullable or all(row[i] is not None for row in rows) for i, (nullable, _) in enumerate(got))


@pytest.mark.parametrize("join", ["LEFT JOIN", "FULL JOIN"])
def test_partitioned_table_on_the_nullable_side(schema: str, join: str) -> None:
    setup(schema, "INSERT INTO parted VALUES (1, 'a')")
    sql = f"SELECT b.k, b.e FROM users u {join} parted b ON b.k = u.id"  # ruff: ignore[hardcoded-sql-expression]
    assert verdicts(schema, sql) == [(True, "OuterJoin")] * 2


# the join prints values it computes and columns of its other side, which the nullable side does not null
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT COALESCE(b.k, 0) FROM users u LEFT JOIN parted b ON b.k = u.id", [(False, "ComputedExpr")]),
        (
            "SELECT 42, 'x', count(*) OVER () FROM users u LEFT JOIN parted b ON b.k = u.id",
            [(False, "ComputedExpr")] * 3,
        ),
        (
            "SELECT x.c, x.d FROM users u LEFT JOIN (SELECT k, 42 AS c, 'x' AS d FROM parted) x ON x.k = u.id",
            [(True, "OuterJoin")] * 2,
        ),
        ("SELECT 42 FROM users u LEFT JOIN parted b ON b.k = u.id", [(False, "ComputedExpr")]),
        (
            "SELECT a.k, b.k FROM parted a LEFT JOIN parted b ON b.k = a.k",
            [(False, "NotNullColumn"), (True, "OuterJoin")],
        ),
        (
            "SELECT a.k, b.k FROM parted a LEFT JOIN parted b ON b.k = a.k + 1 AND b.e = a.e",
            [(False, "NotNullColumn"), (True, "OuterJoin")],
        ),
        (
            "SELECT x.c, COALESCE(x.c, NULL) FROM users u LEFT JOIN (SELECT k, concat(e) AS c FROM parted) x ON x.k = u.id",
            [(True, "OuterJoin"), (True, "OuterJoin")],
        ),
    ],
)
def test_other_outputs_of_a_join_to_a_partitioned_table(
    schema: str, sql: str, expected: list[tuple[bool, str]]
) -> None:
    setup(schema, "SELECT 1")
    assert verdicts(schema, sql) == expected


def test_shadowed_count_is_not_an_operand(schema: str) -> None:
    setup(
        schema,
        ("CREATE FUNCTION count_state(integer, integer) RETURNS integer LANGUAGE sql STRICT AS 'SELECT NULL::integer'"),
        "CREATE AGGREGATE count(integer) (SFUNC = count_state, STYPE = integer, INITCOND = '0')",
    )
    assert verdicts(schema, "SELECT count(id) + 1 FROM users")[0][0]


def test_pruned_partitions_do_not_prove_a_set_operation(schema: str) -> None:
    setup(schema)
    sql = "SELECT e FROM parted WHERE k = ANY (ARRAY[1, $1]) UNION ALL SELECT e FROM parted_1"
    assert verdicts(schema, sql)[0][0]


UNION: Final[LiteralString] = "(SELECT count(*) AS n FROM users UNION ALL SELECT NULL::bigint) s"
POSITIVE: Final[LiteralString] = "(SELECT n FROM nums WHERE n > 0 UNION ALL SELECT NULL::integer) s"


# the plan prints the first branch's expression above a set operation, which says nothing about the other branches
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT n + 1, row_number() OVER () FROM <union>",
        "SELECT n, row_number() OVER () FROM <union>",
        "SELECT coalesce(n, NULL), row_number() OVER () FROM <union>",
        "SELECT n::integer + 1 FROM <union>",
        "SELECT -n + 1 FROM <union>",
        "SELECT n + 1, sum(n) OVER () FROM <union>",
        "SELECT n + 1, k FROM <union> CROSS JOIN generate_series(1, 2) k",
        "SELECT n + 1 FROM <union> ORDER BY n LIMIT 5",
        "SELECT n + 1 FROM <union> GROUP BY n",
        "SELECT n, sum(n) FROM <union> GROUP BY n",
        "SELECT DISTINCT n + 1 FROM <union>",
        "SELECT n + 1, generate_series(1, 2) FROM <union>",
        "SELECT n + (SELECT 1) FROM <union>",
        "SELECT n + 1 FROM <positive>",
        "SELECT n + 1, row_number() OVER () FROM <positive>",
        "SELECT n, row_number() OVER () FROM <positive>",
        "SELECT n, row_number() OVER () FROM (SELECT 1 AS n UNION ALL SELECT NULL::integer) s",
        "SELECT n + 1 FROM (SELECT id AS n FROM users UNION ALL SELECT NULL::integer) s",
        "SELECT n + 1 FROM (SELECT id + 1 AS n FROM users UNION ALL SELECT NULL::integer) s",
        "SELECT n + 1 FROM (SELECT count(*) AS n FROM users UNION SELECT NULL::bigint) s",
        "SELECT n + 1 FROM (SELECT count(*) + 1 AS n FROM users UNION ALL SELECT NULL::bigint) s",
    ],
)
def test_a_value_of_a_set_operation_is_not_proven_by_its_first_branch(schema: str, sql: LiteralString) -> None:
    sql = sql.replace("<union>", UNION).replace("<positive>", POSITIVE)
    setup(schema, "INSERT INTO nums (id, n) VALUES (1, 1)")
    assert run_describe(schema, sql).columns[0].nullable
    with psycopg.connect(schema) as conn:
        assert None in [row[0] for row in conn.execute(sql)]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM <union>",
        "SELECT coalesce(sum(n), 0) FROM <union>",
        "SELECT row_number() OVER () FROM <union>",
        "SELECT coalesce(sum(n), 0) FROM (SELECT 0 AS n UNION ALL SELECT 1) s",
        "SELECT count(*) + 1 FROM (SELECT id AS n FROM users UNION ALL SELECT NULL::integer) s",
        "SELECT count(*) + 1 FROM users",
    ],
)
def test_a_value_computed_above_a_set_operation_is_still_proven(schema: str, sql: str) -> None:
    setup(schema)
    assert verdicts(schema, sql.replace("<union>", UNION)) == [EXPR]
