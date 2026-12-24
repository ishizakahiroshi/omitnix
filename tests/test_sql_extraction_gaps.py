"""SQL the adapters used to lose, or misread, on the way to sqlglot.

Each test is a statement written inline, in a fictional schema, so the input is the whole
story. Grouped by what went wrong rather than by language: the same defect lived in
several adapters at once, and a fix that lands in one of them only is how it came back.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from omitnix.adapters.base import AnalysisRequest, AnalysisResult
from omitnix.model import Capability
from omitnix.reasons import DYNAMIC_SQL, DYNAMIC_TABLE_NAME, SQL_UNSUPPORTED

pytest.importorskip("tree_sitter", reason="the adapters need the tree-sitter binding")
pytest.importorskip("sqlglot", reason="the adapters read SQL with sqlglot")

#: adapter module -> the grammar packages it needs.
_GRAMMARS = {
    "php": ("tree_sitter_php",),
    "python": ("tree_sitter_python",),
    "go": ("tree_sitter_go",),
    "rust": ("tree_sitter_rust",),
    "tsjs": ("tree_sitter_typescript", "tree_sitter_javascript"),
}


def analyze(tmp_path: Path, module: str, rel: str, text: str) -> AnalysisResult:
    for package in _GRAMMARS[module]:
        pytest.importorskip(package, reason=f"the {module} adapter needs {package}")
    adapter = importlib.import_module(f"omitnix.adapters.{module}").ADAPTER
    absolute = tmp_path / rel
    absolute.parent.mkdir(parents=True, exist_ok=True)
    absolute.write_text(text, encoding="utf-8")
    result = adapter.analyze(
        AnalysisRequest(path=rel, absolute_path=absolute, text=text)
    )
    assert result.unknown_reason is None, result.unknown_reason
    return result


def codes(result: AnalysisResult) -> set[str]:
    return {item.code for item in result.unresolved}


def tables(result: AnalysisResult) -> set[str]:
    return set(result.values.get(Capability.READS) or []) | set(
        result.values.get(Capability.WRITES) or []
    )


# --- a statement sqlglot only knew as a command is counted, in PHP too -------------


def test_php_counts_a_statement_sqlglot_read_only_as_a_command(tmp_path: Path) -> None:
    """The other adapters already said so; PHP kept a copy of the code without it."""
    result = analyze(
        tmp_path,
        "php",
        "settings.php",
        "<?php\n$pdo->exec(\"REPLACE INTO settings (k, v) VALUES ('a', 'b')\");\n",
    )
    assert SQL_UNSUPPORTED in codes(result)


# --- a statement nested inside a concatenation is still read ----------------------


@pytest.mark.parametrize(
    ("module", "rel", "text"),
    [
        (
            "tsjs",
            "label.js",
            'const label = "Orders: " + db.prepare('
            '"SELECT count(*) AS n FROM orders WHERE paid = 1").get().n;\n',
        ),
        (
            "python",
            "total.py",
            'total = 1 + cur.execute("SELECT id FROM orders WHERE paid = 1").rowcount\n',
        ),
        (
            "php",
            "label.php",
            "<?php\n$label = 'Orders: ' . $db->query("
            "'SELECT COUNT(*) FROM orders WHERE paid = 1')->fetchColumn();\n",
        ),
        (
            "go",
            "count.go",
            "package main\n\nfunc count() string {\n"
            '\treturn "Orders: " + run("SELECT id FROM orders WHERE paid = 1")\n}\n',
        ),
        (
            "rust",
            "count.rs",
            "fn count() -> i64 {\n"
            '    1 + conn.query_row("SELECT count(*) FROM orders WHERE paid = 1", [], '
            "|r| r.get(0)).unwrap()\n}\n",
        ),
    ],
)
def test_a_statement_inside_a_call_in_a_concatenation_is_read(
    tmp_path: Path, module: str, rel: str, text: str
) -> None:
    result = analyze(tmp_path, module, rel, text)
    assert "orders" in tables(result)


def test_the_operands_of_a_concatenation_are_still_read_once_as_one_statement(
    tmp_path: Path,
) -> None:
    """What the containment rule was for: the halves are not read on their own."""
    result = analyze(
        tmp_path,
        "php",
        "delete.php",
        "<?php\n$db->query('DELETE FROM orders WHERE id = ' . $id);\n",
    )
    assert tables(result) == {"orders"}
    assert DYNAMIC_SQL in codes(result)


# --- a parenthesised Python template is a template --------------------------------


def test_a_parenthesised_percent_template_is_assembled_at_run_time(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "python",
        "report.py",
        'sql = ("SELECT id FROM orders_%s "\n       "WHERE paid = 1") % year\n',
    )
    assert DYNAMIC_SQL in codes(result)
    assert "orders_" not in tables(result)


def test_a_parenthesised_format_template_is_assembled_at_run_time(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "python",
        "report.py",
        "sql = (\"SELECT id FROM orders WHERE name = '{}'\").format(name)\n",
    )
    assert DYNAMIC_SQL in codes(result)
    assert tables(result) == {"orders"}


# --- a hole written against a name makes the name a run-time value ------------------


def test_php_interpolation_after_a_table_prefix_is_a_dynamic_table(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "php",
        "suffix.php",
        '<?php\n$db->query("SELECT id FROM wp_{$suffix} WHERE id = 1");\n',
    )
    assert "wp_" not in tables(result)
    assert DYNAMIC_TABLE_NAME in codes(result)


def test_go_verb_after_a_table_prefix_is_a_dynamic_table(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "go",
        "log.go",
        "package main\n\nimport \"fmt\"\n\nfunc q(y string) string {\n"
        '\treturn fmt.Sprintf("UPDATE log_%s SET a = 1 WHERE id = 2", y)\n}\n',
    )
    assert "log_" not in tables(result)
    assert DYNAMIC_TABLE_NAME in codes(result)


def test_a_hole_after_whitespace_leaves_the_table_name_alone(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "php",
        "where.php",
        "<?php\n$db->query(\"SELECT id FROM orders \" . $where);\n",
    )
    assert tables(result) == {"orders"}
    assert DYNAMIC_TABLE_NAME not in codes(result)


# --- an escape written in the source is the character it stands for ---------------


@pytest.mark.parametrize(
    ("module", "rel", "text"),
    [
        ("python", "a.py", 'cur.execute("SELECT id\\nFROM orders\\nWHERE id = 1")\n'),
        (
            "python",
            "b.py",
            'cur.execute("SELECT id\\n"\n            "FROM orders\\tWHERE id = 1")\n',
        ),
        (
            "go",
            "a.go",
            'package a\n\nfunc f() { db.Query("SELECT id\\nFROM orders\\nWHERE id = 1") }\n',
        ),
        (
            "rust",
            "a.rs",
            'fn f(c: &Connection) { c.query("SELECT id\\nFROM orders\\nWHERE id = 1"); }\n',
        ),
        (
            "rust",
            "b.rs",
            'fn f(c: &Connection) { c.query("SELECT id FROM orders \\\n    WHERE id = 1"); }\n',
        ),
        ("tsjs", "a.ts", 'db.query("SELECT id\\nFROM orders\\nWHERE id = 1");\n'),
        ("tsjs", "b.ts", "db.query(`SELECT id\\nFROM orders\\nWHERE id = 1`);\n"),
        ("php", "a.php", '<?php\n$db->query("SELECT id\\nFROM orders\\nWHERE id = 1");\n'),
        ("php", "b.php", "<?php\n$db->query('SELECT id FROM orders WHERE name = \\'x\\'');\n"),
    ],
)
def test_an_escape_does_not_hide_the_statement_around_it(
    tmp_path: Path, module: str, rel: str, text: str
) -> None:
    r"""``"SELECT id\nFROM orders"`` used to reach the SQL reader with a backslash and an
    ``n`` in it. ``nFROM`` is not the word FROM, so the string was not recognised as SQL
    and the file was ``analyzed`` with no tables and no reason."""
    result = analyze(tmp_path, module, rel, text)
    assert tables(result) == {"orders"}
    assert codes(result) == set()


def test_a_raw_string_keeps_its_backslash(tmp_path: Path) -> None:
    result = analyze(
        tmp_path,
        "python",
        "a.py",
        "cur.execute(r\"SELECT id FROM orders WHERE name REGEXP '^\\d+$'\")\n",
    )
    assert tables(result) == {"orders"}


@pytest.mark.parametrize(
    ("written", "meant"),
    [
        ("\\n", "\n"),
        ("\\'", "'"),
        ("\\\\", "\\"),
        ("\\$", "$"),
        ("\\\n", ""),
        ("\\x41", "A"),
        ("\\u0041", "A"),
        ("\\u{41}", "A"),
        ("\\101", "A"),
        # Half of a surrogate pair is not a character, and an unknown name is not ours to
        # look up: both stay as written.
        ("\\ud83d", "\\ud83d"),
        ("\\N{BULLET}", "\\N{BULLET}"),
        ("\\u{99999999}", "\\u{99999999}"),
    ],
)
def test_unescape(written: str, meant: str) -> None:
    from omitnix.adapters._extract import unescape

    assert unescape(written) == meant


# --- a comment in front of a statement is not a reason to miss it -----------------


@pytest.mark.parametrize(
    "sql",
    [
        "/* orders_list */ SELECT id FROM orders WHERE id = 1",
        "\n-- the active ones\nSELECT id FROM orders WHERE id = 1\n",
        "/*+ hint */ /* two */ update orders set paid = 1 where id = 1",
        "# orders_list\nSELECT id FROM orders WHERE id = 1",
    ],
)
def test_a_statement_behind_a_comment_is_read(tmp_path: Path, sql: str) -> None:
    result = analyze(tmp_path, "python", "a.py", f'cur.execute("""{sql}""")\n')
    assert tables(result) == {"orders"}


@pytest.mark.parametrize("name", ["orders", "`orders`"])
def test_a_backslash_named_as_the_escape_character_is_read(tmp_path: Path, name: str) -> None:
    """MySQL takes the backslash in ``ESCAPE '\\'`` for the start of an escape. SQLite does
    not, and allows backticks as well, so a statement written for it needs its own try."""
    result = analyze(
        tmp_path,
        "php",
        "a.php",
        f"<?php\n$db->query(\"SELECT id FROM {name} WHERE b LIKE ? ESCAPE '\\\\' LIMIT 1\");\n",
    )
    assert tables(result) == {"orders"}
    assert codes(result) == set()


def test_a_commented_out_statement_is_not_read(tmp_path: Path) -> None:
    result = analyze(
        tmp_path, "python", "a.py", 'x = "/* SELECT id FROM orders WHERE id = 1 */ done"\n'
    )
    assert tables(result) == set()


# --- a long column list is still one statement ------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT " + ", ".join(f"o.column_{n}" for n in range(80)) + " FROM orders o",
        "select " + ", ".join(f"o.column_{n}" for n in range(80)) + " from orders o where 1 = 1",
        "WITH recent (" + ", ".join(f"column_{n}" for n in range(80)) + ") AS "
        "(SELECT * FROM orders) SELECT 1 FROM recent",
    ],
)
def test_the_length_of_a_column_list_does_not_hide_the_statement(
    tmp_path: Path, sql: str
) -> None:
    """The word FROM was looked for in the first 600 characters only. A statement that
    names enough columns was taken for prose, and the file read as touching no table."""
    assert tables(analyze(tmp_path, "python", "a.py", f'cur.execute("{sql}")\n')) == {"orders"}
