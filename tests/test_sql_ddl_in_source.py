"""CREATE, ALTER and DROP TABLE written as a string in a program.

A ``.sql`` file was read for these and a program was not: a migration written in Python
was ``analyzed`` with no tables and no reason. The other half of this file is what must
stay out, because the same words open error messages and documentation.
"""

from __future__ import annotations

import pytest

from omitnix.model import Capability
from omitnix.reasons import DYNAMIC_TABLE_NAME, SQL_UNREADABLE, SQL_UNSUPPORTED

from .test_sql_extraction_gaps import analyze, codes, tables


def written(result) -> set[str]:
    return set(result.values.get(Capability.WRITES) or [])


@pytest.mark.parametrize(
    ("module", "rel", "text"),
    [
        ("python", "a.py", 'cur.execute("CREATE TABLE payments (id INT, paid INT)")\n'),
        (
            "php",
            "a.php",
            "<?php\n$pdo->exec('CREATE TABLE IF NOT EXISTS `payments` (`id` int, KEY `k` (`id`)) "
            "ENGINE=InnoDB');\n",
        ),
        ("go", "a.go", 'package a\n\nfunc f() { db.Exec("ALTER TABLE payments ADD note TEXT") }\n'),
        ("rust", "a.rs", 'fn f(c: &C) { c.execute("DROP TABLE IF EXISTS payments", []); }\n'),
        ("tsjs", "a.ts", "db.exec(`\n  CREATE TABLE payments (\n    id INT\n  );\n`);\n"),
    ],
)
def test_a_table_made_or_changed_by_a_program_is_a_write(
    tmp_path, module: str, rel: str, text: str
) -> None:
    result = analyze(tmp_path, module, rel, text)
    assert written(result) == {"payments"}
    assert codes(result) == set()


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("CREATE TEMPORARY TABLE payments (id INT)", {"payments"}),
        ("CREATE TABLE payments AS SELECT id FROM orders", {"payments", "orders"}),
        ("CREATE TABLE payments LIKE orders", {"payments", "orders"}),
        ("CREATE TABLE shop.payments (id INT)", {"payments"}),
        ('CREATE TABLE "payments" (id INT)', {"payments"}),
        ("CREATE TABLE payments SELECT id FROM orders", {"payments", "orders"}),
        ("CREATE TABLE payments WITH (fillfactor=70) AS SELECT id FROM orders",
         {"payments", "orders"}),
        ("CREATE TABLE payments_2026 PARTITION OF payments FOR VALUES FROM (1) TO (2)",
         {"payments_2026", "payments"}),
        ("ALTER TABLE [payments] WITH CHECK ADD CONSTRAINT c FOREIGN KEY (a) REFERENCES orders (a)",
         {"payments", "orders"}),
        ("CREATE TABLE payments -- one row per payment\n(id INT)", {"payments"}),
        ("CREATE TABLE payments /* one row per payment */ (id INT)", {"payments"}),
        ("CREATE TEMPORARY TABLE payments ENGINE=MEMORY AS SELECT id FROM orders",
         {"payments", "orders"}),
        ("CREATE TABLE payments CLONE orders", {"payments", "orders"}),
        ("ALTER TABLE payments RENAME TO receipts", {"payments", "receipts"}),
        ("ALTER TABLE ONLY payments ADD CONSTRAINT p PRIMARY KEY (id)", {"payments"}),
        ("ALTER TABLE payments CHANGE note remark INT", {"payments"}),
        ("DROP TABLE payments", {"payments"}),
        ("DROP TABLE payments, orders CASCADE;", {"payments", "orders"}),
        ("-- new in 2\nDROP TABLE payments;\nCREATE TABLE payments (id INT)", {"payments"}),
    ],
)
def test_the_forms_a_program_writes(tmp_path, sql: str, expected: set[str]) -> None:
    assert tables(analyze(tmp_path, "python", "a.py", f"cur.execute('''{sql}''')\n")) == expected


@pytest.mark.parametrize(
    "text",
    [
        "CREATE TABLE",
        "DROP TABLE ",
        "CREATE TABLE failed",
        "CREATE TABLE failed: disk full",
        "CREATE TABLE orders",
        "CREATE VIRTUAL TABLE orders USING fts5 failed: disk full",
        "CREATE TABLE AS SELECT is not supported here",
        "DROP TABLE is not allowed in this mode",
        "DROP TABLE CASCADE",
        "DROP TABLE RESTRICT;",
        "DROP TABLE, CREATE TABLE and ALTER TABLE need the owner role",
        "ALTER TABLE statements add a column at a time",
        "ALTER TABLE cannot run inside a transaction",
        "ALTER TABLE ADD COLUMN is not supported here",
        "ALTER TABLE ADD PARTITION is not supported here",
        "ALTER TABLE ADD CHECK is not supported here",
        "DROP TABLE orders before running the import again",
        "Create table orders (one row per order)",
        "create table orders (id int)",
        "Drop table orders",
        "alter table orders add column note text",
        "To start again: DROP TABLE orders",
    ],
)
def test_a_sentence_about_a_table_is_not_a_statement(tmp_path, text: str) -> None:
    result = analyze(tmp_path, "python", "a.py", f'raise Error("{text}")\n')
    assert tables(result) == set()
    assert codes(result) == set()


def test_a_table_name_chosen_at_run_time_is_reported(tmp_path) -> None:
    result = analyze(
        tmp_path, "php", "a.php", '<?php\n$pdo->exec("DROP TABLE IF EXISTS {$name}");\n'
    )
    assert tables(result) == set()
    assert DYNAMIC_TABLE_NAME in codes(result)


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("CREATE TABLE orders (id INT", SQL_UNREADABLE),
        ("CREATE VIRTUAL TABLE orders USING fts5(note)", SQL_UNSUPPORTED),
        ("ALTER TABLE orders VALIDATE CONSTRAINT belongs", SQL_UNSUPPORTED),
        ("ALTER TABLE orders NOCHECK CONSTRAINT ALL", SQL_UNSUPPORTED),
        ("ALTER TABLE orders SWITCH TO receipts", SQL_UNSUPPORTED),
        ("ALTER TABLE orders PARTITION BY HASH (id)", SQL_UNSUPPORTED),
        ("CREATE TEMP TABLE recent ON COMMIT DROP AS SELECT id FROM orders", SQL_UNSUPPORTED),
    ],
)
def test_a_statement_that_cannot_be_read_leaves_a_reason(tmp_path, sql: str, code: str) -> None:
    result = analyze(tmp_path, "python", "a.py", f'cur.execute("{sql}")\n')
    assert codes(result) == {code}


@pytest.mark.parametrize(
    "action",
    ["ROW_FORMAT=DYNAMIC", "MAX_ROWS = 5", "DEFAULT CHARACTER SET utf8mb4", "COLLATE utf8mb4_bin"],
)
def test_a_table_option_is_a_change_or_a_reason(tmp_path, action: str) -> None:
    """sqlglot 30.18.0 cannot read these and 30.41.0 can. Neither is a blank."""
    result = analyze(tmp_path, "python", "a.py", f'cur.execute("ALTER TABLE orders {action}")\n')
    assert (written(result), codes(result)) in (({"orders"}, set()), (set(), {SQL_UNSUPPORTED}))
