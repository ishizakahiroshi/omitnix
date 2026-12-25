"""Which names in a statement are tables, and which of them it writes.

Asked of :func:`omitnix.adapters._sql.read_sql` directly: the question is about one SQL
statement, whatever language it was written in. Every name is invented.
"""

from __future__ import annotations

import logging

import pytest

pytest.importorskip("sqlglot", reason="SQL is read with sqlglot")

from omitnix.adapters._sql import read_sql  # noqa: E402


def roles(sql: str) -> tuple[set[str], set[str]]:
    reading = read_sql(sql)
    assert reading.parsed, sql
    return set(reading.reads), set(reading.writes)


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE customers DROP INDEX IF EXISTS by_name",
        "ALTER TABLE customers DROP INDEX by_name",
        "ALTER TABLE customers DROP KEY by_name",
        "ALTER TABLE customers DROP CONSTRAINT by_name",
        "ALTER TABLE customers DROP CONSTRAINT IF EXISTS by_name",
        "ALTER TABLE customers DROP FOREIGN KEY by_name",
        "DROP INDEX by_name ON customers",
        "CREATE INDEX by_name ON customers (name)",
        "DROP TRIGGER by_name ON customers",
        "CREATE TRIGGER by_name AFTER INSERT ON customers FOR EACH ROW EXECUTE FUNCTION f()",
    ],
)
def test_an_index_or_a_constraint_is_not_a_table(sql: str) -> None:
    """The name used to become a row of the reverse index: a table nobody has."""
    assert roles(sql) == (set(), {"customers"})


@pytest.mark.parametrize(
    "sql",
    [
        "DROP INDEX by_name",
        "ALTER INDEX by_name RENAME TO by_full_name",
        "CREATE DATABASE shop",
        "DROP DATABASE IF EXISTS shop",
        "USE shop",
        "CREATE SEQUENCE order_numbers",
        "DROP SEQUENCE order_numbers",
        "DROP FUNCTION order_total",
        "DROP PROCEDURE close_month",
        "DROP TRIGGER on_order",
        "COMMENT ON SCHEMA shop IS 'x'",
        "COMMENT ON INDEX by_name IS 'x'",
        "COMMENT ON SEQUENCE order_numbers IS 'x'",
        "COMMENT ON FUNCTION order_total IS 'x'",
        "COMMENT ON FUNCTION order_total(int) IS 'x'",
        "COMMENT ON DATABASE shop IS 'x'",
        "GRANT USAGE ON SCHEMA shop TO app",
        "GRANT USAGE ON SEQUENCE order_numbers TO app",
        "GRANT EXECUTE ON FUNCTION order_total TO app",
        "REVOKE ALL ON SCHEMA shop FROM app",
        "REVOKE CONNECT ON DATABASE shop FROM app",
    ],
)
def test_a_statement_about_something_else_names_no_table(sql: str) -> None:
    assert roles(sql) == (set(), set())


@pytest.mark.parametrize(
    "sql",
    [
        "COMMENT ON TABLE orders IS 'x'",
        "COMMENT ON VIEW orders IS 'x'",
        "COMMENT ON MATERIALIZED VIEW orders IS 'x'",
        "GRANT SELECT ON orders TO app",
        "GRANT SELECT ON TABLE orders TO app",
        "REVOKE SELECT ON orders FROM app",
    ],
)
def test_a_comment_or_a_permission_on_a_table_still_names_it(sql: str) -> None:
    assert roles(sql) == ({"orders"}, set())


def test_the_table_a_constraint_trigger_refers_to_is_read() -> None:
    assert roles(
        "CREATE CONSTRAINT TRIGGER t AFTER INSERT ON order_items FROM orders "
        "FOR EACH ROW EXECUTE FUNCTION f()"
    ) == ({"orders"}, {"order_items"})


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE order_items (id INT, order_id INT REFERENCES orders (id))",
        "CREATE TABLE order_items (id INT, FOREIGN KEY (order_id) REFERENCES orders (id))",
        "ALTER TABLE order_items ADD CONSTRAINT c FOREIGN KEY (order_id) REFERENCES orders (id)",
        "CREATE TABLE order_items (LIKE orders)",
        "CREATE TABLE order_items AS SELECT id FROM orders",
    ],
)
def test_creating_a_table_does_not_write_the_tables_it_refers_to(sql: str) -> None:
    """A foreign key's target was listed under ``written_by`` of every migration that
    pointed at it, while the same key added by ALTER TABLE was a read."""
    assert roles(sql) == ({"orders"}, {"order_items"})


@pytest.mark.parametrize(
    ("sql", "reads", "writes"),
    [
        (
            "MERGE INTO customers AS t USING staging AS s ON t.id = s.id "
            "WHEN MATCHED THEN UPDATE SET t.name = s.name "
            "WHEN NOT MATCHED THEN INSERT (id) VALUES (s.id)",
            {"staging"},
            {"customers"},
        ),
        ("ALTER TABLE orders RENAME TO archived_orders", set(), {"orders", "archived_orders"}),
        ("COPY orders FROM 'orders.csv'", set(), {"orders"}),
        ("COPY orders TO 'orders.csv'", {"orders"}, set()),
        (
            "WITH gone AS (DELETE FROM orders WHERE paid = 1 RETURNING id) "
            "INSERT INTO archived_orders SELECT id FROM gone",
            set(),
            {"orders", "archived_orders"},
        ),
        ("DROP TABLE orders, customers", set(), {"orders", "customers"}),
        ("DROP VIEW recent_orders", set(), {"recent_orders"}),
        ("TRUNCATE TABLE orders", set(), {"orders"}),
    ],
)
def test_what_a_statement_changes_is_a_write(
    sql: str, reads: set[str], writes: set[str]
) -> None:
    assert roles(sql) == (reads, writes)


@pytest.mark.parametrize(
    ("sql", "reads"),
    [
        # The name inside the definition is the table; the one outside is the CTE.
        (
            "WITH orders AS (SELECT id FROM orders WHERE paid = 1) SELECT id FROM orders",
            {"orders"},
        ),
        ("WITH a AS (SELECT id FROM b), b AS (SELECT id FROM orders) SELECT id FROM a, b",
         {"b", "orders"}),
        # A schema in front of the name says it is a table.
        ("WITH orders AS (SELECT 1 AS id) SELECT id FROM shop.orders", {"orders"}),
        # A query name is matched the way SQL matches an unquoted name.
        ("WITH Recent AS (SELECT id FROM orders) SELECT id FROM recent", {"orders"}),
        # Recursive, with the keyword and in the dialects that have no keyword for it.
        (
            "WITH RECURSIVE tree AS (SELECT id FROM nodes UNION ALL "
            "SELECT n.id FROM nodes n JOIN tree t ON n.parent = t.id) SELECT id FROM tree",
            {"nodes"},
        ),
        (
            "WITH tree AS (SELECT id FROM nodes UNION ALL "
            "SELECT n.id FROM nodes n JOIN tree t ON n.parent = t.id) SELECT id FROM tree",
            {"nodes"},
        ),
        ("WITH a AS (SELECT id FROM orders) SELECT id FROM a UNION SELECT id FROM a", {"orders"}),
        ("SELECT id FROM (WITH a AS (SELECT id FROM orders) SELECT id FROM a) x", {"orders"}),
    ],
)
def test_a_query_name_hides_a_table_only_where_it_is_in_scope(
    sql: str, reads: set[str]
) -> None:
    """``WITH orders AS (SELECT ... FROM orders)`` used to read as touching no table."""
    assert roles(sql) == (reads, set())


def test_a_run_time_table_name_after_drop_index_is_not_a_table() -> None:
    reading = read_sql("DROP INDEX by_name ON omitnix_placeholder")
    assert (reading.reads, reading.writes, reading.dynamic_table) == ((), (), True)


def test_an_insert_target_is_a_table_whatever_the_query_names_are() -> None:
    assert roles(
        "WITH orders AS (SELECT id FROM staging) INSERT INTO orders SELECT id FROM orders"
    ) == ({"staging"}, {"orders"})


@pytest.mark.parametrize(
    ("sql", "reads", "writes"),
    [
        (
            "CREATE TABLE `order_items` (\n"
            "  `id` int NOT NULL AUTO_INCREMENT,\n"
            "  `order_id` int DEFAULT NULL COMMENT 'which order',\n"
            "  PRIMARY KEY (`id`),\n"
            "  KEY `by_order` (`order_id`),\n"
            "  CONSTRAINT `belongs` FOREIGN KEY (`order_id`) REFERENCES `orders` (`id`)\n"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
            {"orders"},
            {"order_items"},
        ),
        ("CREATE TABLE IF NOT EXISTS `order_copy` LIKE `orders`", {"orders"}, {"order_copy"}),
        ("ALTER TABLE orders CHANGE note remark INT", set(), {"orders"}),
        ("ALTER TABLE orders MODIFY COLUMN note TEXT", set(), {"orders"}),
        ("EXPLAIN SELECT id FROM orders", {"orders"}, set()),
    ],
)
def test_a_statement_only_mysql_understands_is_read(
    sql: str, reads: set[str], writes: set[str]
) -> None:
    """The default dialect does not refuse these. It returns an opaque command, which
    ended the search for a dialect, so no table of a MySQL dump was in the index."""
    assert roles(sql) == (reads, writes)
    assert read_sql(sql).unsupported == 0


def test_the_statements_around_one_only_mysql_understands_keep_their_reading() -> None:
    """MySQL takes a name in double quotes for a string, so it must not read the rest."""
    reading = read_sql(
        'SELECT id FROM "customers"; ALTER TABLE orders CHANGE note remark INT'
    )
    assert (reading.reads, reading.writes, reading.unsupported) == (
        ("customers",),
        ("orders",),
        0,
    )


@pytest.mark.parametrize(
    "sql",
    ["SHOW COLUMNS FROM orders", "SHOW CREATE TABLE orders", "SET NAMES utf8", "CALL close(1)"],
)
def test_a_statement_that_shows_no_table_to_any_dialect_stays_unsupported(sql: str) -> None:
    """MySQL's dialect reads some of these and drops the table they name. Taking that for
    an answer would lose the reason and gain nothing."""
    reading = read_sql(sql)
    assert (reading.reads, reading.writes, reading.unsupported) == ((), (), 1)


@pytest.mark.parametrize(
    "body",
    [
        "REPLACE INTO orders SELECT id FROM customers",
        "CALL close(1)",
        "BEGIN REPLACE INTO orders SELECT id FROM customers; END",
        "BEGIN SHOW COLUMNS FROM orders; END",
    ],
)
def test_a_routine_with_a_statement_nobody_could_read_stays_unsupported(body: str) -> None:
    """MySQL's dialect reads the routine and leaves the statement in it a command. Taken
    for an answer, the file had no table and no reason."""
    reading = read_sql(f"CREATE DEFINER=`app`@`%` PROCEDURE `nightly`() {body}")
    assert (reading.reads, reading.writes, reading.unsupported) == ((), (), 1)


@pytest.mark.parametrize(
    ("body", "reads", "writes"),
    [
        ("TRUNCATE orders", set(), {"orders"}),
        ("BEGIN DROP TABLE IF EXISTS orders; END", set(), {"orders"}),
        ("BEGIN DROP INDEX by_name ON orders; END", set(), {"orders"}),
        ("BEGIN ALTER TABLE orders DROP INDEX by_name; END", set(), {"orders"}),
        ("CREATE TABLE recent LIKE orders", {"orders"}, {"recent"}),
    ],
)
@pytest.mark.parametrize("definer", ["", "DEFINER=`app`@`%` "])
def test_a_table_a_routine_makes_changes_or_drops_is_written(
    definer: str, body: str, reads: set[str], writes: set[str]
) -> None:
    """Only a statement at the top was a write; the same one in a body was a read."""
    assert roles(f"CREATE {definer}PROCEDURE nightly() {body}") == (reads, writes)


def test_the_parser_does_not_print_its_own_warnings(caplog: pytest.LogCaptureFixture) -> None:
    """The fallback is reported as ``sql_unsupported``. Printed as well, one line per
    statement and with no file name, it buried the run's own output."""
    with caplog.at_level(logging.WARNING):
        assert read_sql("REPLACE INTO settings (k) VALUES ('a')").unsupported == 1
    assert caplog.records == []
