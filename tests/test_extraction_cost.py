"""The cost of reading a file grows with its size, not with the square of it.

One crafted file in a scanned repository should not hold up a run or a gate: the
patterns below run on every string and comment line before anything decides whether it
is SQL, and the candidate list holds every string in the file.

Timed with a bound far above what the linear versions need and far below what the
quadratic ones took (minutes at these sizes), so a slow machine does not fail them.
"""

from __future__ import annotations

import importlib
import time
from pathlib import Path

import pytest

from omitnix.adapters.base import AnalysisRequest

_LONG = 200_000
_BOUND_SECONDS = 5.0


def _elapsed(action) -> float:
    started = time.perf_counter()
    action()
    return time.perf_counter() - started


@pytest.mark.parametrize(
    ("module", "attribute", "text"),
    [
        ("omitnix.adapters._sql", "FORMAT_SPEC", "%" + "0" * _LONG),
        ("omitnix.adapters.python", "_PYTHON_TEMPLATE", "%" + "0" * _LONG),
        ("omitnix.adapters.go", "_GO_VERB", "%" + "0" * _LONG),
        ("omitnix.adapters._extract", "_COMMENT_CLOSER", "x" + "*" * _LONG),
    ],
    ids=["format_spec", "python_template", "go_verb", "extract_closer"],
)
def test_the_patterns_run_in_linear_time(module: str, attribute: str, text: str) -> None:
    pattern = getattr(importlib.import_module(module), attribute)
    assert _elapsed(lambda: pattern.subn("", text)) < _BOUND_SECONDS


def test_the_format_pattern_still_matches_what_it_matched() -> None:
    from omitnix.adapters._sql import FORMAT_SPEC

    for spec in ("%s", "%05d", "%1$s", "%-10.2f", "%%", "% d", "%+.3e"):
        assert FORMAT_SPEC.fullmatch(spec), spec
    assert not FORMAT_SPEC.fullmatch("%" + "0" * 50)


def test_the_go_verb_still_matches_what_it_matched() -> None:
    from omitnix.adapters.go import _GO_VERB

    for verb in ("%v", "%05d", "%-8s", "%q", "%*d", "%.2f", "%%"):
        assert _GO_VERB.fullmatch(verb), verb


def test_the_comment_closer_still_strips_a_closer() -> None:
    from omitnix.adapters import _extract

    assert _extract._COMMENT_CLOSER.sub("", "Lists orders. **/").strip() == "Lists orders."


@pytest.mark.parametrize(
    ("module", "grammar", "rel", "source"),
    [
        ("php", "tree_sitter_php", "many.php", "<?php\n" + "'a';\n" * 20_000),
        ("python", "tree_sitter_python", "many.py", "'a'\n" * 20_000),
        ("rust", "tree_sitter_rust", "many.rs", "fn f() {\n" + '    "a";\n' * 20_000 + "}\n"),
    ],
    ids=["php", "python", "rust"],
)
def test_many_short_strings_are_deduplicated_in_linear_time(
    tmp_path: Path, module: str, grammar: str, rel: str, source: str
) -> None:
    """Every string is a candidate. Comparing each with every kept one was quadratic."""
    pytest.importorskip("tree_sitter")
    pytest.importorskip("sqlglot")
    pytest.importorskip(grammar)
    adapter = importlib.import_module(f"omitnix.adapters.{module}").ADAPTER
    absolute = tmp_path / rel
    absolute.write_text(source, encoding="utf-8")
    request = AnalysisRequest(path=rel, absolute_path=absolute, text=source)
    assert _elapsed(lambda: adapter.analyze(request)) < 4 * _BOUND_SECONDS


@pytest.mark.parametrize(
    "opening",
    ["", "WITH recent AS (SELECT 1 AS id) ", "INSERT INTO archive (id) "],
    ids=["select", "with", "insert"],
)
def test_a_long_union_is_read_in_linear_time(opening: str) -> None:
    """Each branch sits one level deeper than the next, and every table was followed up
    to the top to see whether a ``WITH`` names it, also where no ``WITH`` could."""
    pytest.importorskip("sqlglot")
    from omitnix.adapters._sql import read_sql

    count = 8_000
    sql = opening + " UNION ALL ".join(f"SELECT id FROM t{n}" for n in range(count))
    readings = []
    assert _elapsed(lambda: readings.append(read_sql(sql))) < _BOUND_SECONDS
    assert len(readings[0].reads) == count


@pytest.mark.parametrize(
    "sql",
    [
        "WITH recent AS (SELECT id FROM orders) {chain}",
        "WITH recent AS (SELECT id FROM orders), again AS ({chain}) SELECT id FROM again",
        "WITH recent AS (SELECT id FROM orders UNION ALL {chain}) SELECT id FROM recent",
        "WITH RECURSIVE recent AS (SELECT id FROM orders UNION ALL {chain}) SELECT id FROM recent",
    ],
    ids=["outside", "next_definition", "own_definition", "recursive"],
)
def test_a_query_name_used_all_along_a_union_is_read_in_linear_time(sql: str) -> None:
    """Each use of the name was followed up through every branch above it."""
    pytest.importorskip("sqlglot")
    from omitnix.adapters._sql import read_sql

    chain = " UNION ALL ".join(["SELECT id FROM recent"] * 6_000)
    readings = []
    assert _elapsed(lambda: readings.append(read_sql(sql.format(chain=chain)))) < _BOUND_SECONDS
    assert readings[0].reads == ("orders",)
