"""The command line contract: what each flag does, and what each exit code means.

The exit codes are the part other tools consume, so they are asserted directly rather
than through the text of a message: 3 for a generated document that is out of date, 2 for
a configuration this tool refuses to guess at, and 1 for a file an adapter claimed and
could not read *in a repository that asked to fail on that* -- which is why several tests
below appear in pairs, one for the default and one for ``fail_on_unknown: true``.

A file no adapter claims is the other half of "not analyzed" and never reaches 1. It is
counted by extension instead, which is asserted here too: the number has to survive, and
the 95 lines naming Markdown files one by one do not.
"""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from omitnix import __version__
from omitnix.cli import EXIT_ERROR, EXIT_OK, EXIT_STALE, EXIT_UNKNOWN, main

from .conftest import EXPORT_FLOW, ORDERS_FLOW, PLAIN_NOTE, REINDEX_FLOW, write_repo

CONFIG_YAML = """
include:
  - '**/*.flow'
  - '**/*.note'
authentication_functions:
  - require_session
authorization_functions:
  - apply_visibility_filter
"""


def clean_repo(tmp_path: Path) -> Path:
    """A repository whose every discovered file has an adapter, so a run can succeed."""
    write_repo(
        tmp_path,
        {
            ".omitnix.yaml": CONFIG_YAML,
            "api/orders_list.flow": ORDERS_FLOW,
            "batch/reindex.flow": REINDEX_FLOW,
            "docs/RELEASE.note": PLAIN_NOTE,
        },
    )
    return tmp_path


def run(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(args, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _git_commit(root: Path) -> None:
    for command in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "tests@example.invalid"],
        ["git", "config", "user.name", "omitnix tests"],
        ["git", "config", "commit.gpgsign", "false"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(command, cwd=root, check=True, capture_output=True, text=True)


def test_help_exits_zero() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0


def test_full_run_writes_only_the_json_index(tmp_path: Path, with_test_adapters: None) -> None:
    """The one generated document. A Markdown rendering used to sit next to it; it was
    removed once a second tool started reading the JSON and writing the readable document
    itself, so this run must not leave one behind."""
    root = clean_repo(tmp_path)
    code, out, _ = run(["--root", str(root)])
    assert code == EXIT_OK
    assert (root / ".omitnix" / "index.json").is_file()
    assert not (root / ".omitnix" / "index.md").exists()
    assert "Coverage: 3/3 analyzed" in out


def test_a_run_says_out_loud_that_the_table_list_may_be_short(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Printed as well as written.

    The reverse index is the half of the output people quote without opening the file
    records, and the sentence it must never be allowed to imply is "nothing touches this
    table". A run that could not read a statement says so where the run is read.
    """
    root = clean_repo(tmp_path)
    write_repo(root, {"api/orders_export.flow": EXPORT_FLOW})
    code, _, err = run(["--root", str(root)])
    assert code == EXIT_OK
    assert "the table list may be incomplete" in err


def test_a_run_that_read_everything_says_nothing_about_the_table_list(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The control. A notice on every run is a notice nobody reads."""
    code, _, err = run(["--root", str(clean_repo(tmp_path))])
    assert code == EXIT_OK
    assert "table list" not in err


@pytest.mark.parametrize(
    ("config", "said"),
    [
        (
            None,
            "omitnix: authentication and authorization were not looked for. List the names of "
            "your functions under authentication_functions and authorization_functions in "
            ".omitnix.yaml to have them looked for.",
        ),
        (
            "authentication_functions: [require_session]\n",
            "omitnix: authorization was not looked for. List the names of your functions under "
            "authorization_functions in .omitnix.yaml to have it looked for.",
        ),
        (
            "authentication_functions: []\nauthorization_functions: [apply_visibility_filter]\n",
            "omitnix: authentication was not looked for. List the names of your functions under "
            "authentication_functions in .omitnix.yaml to have it looked for.",
        ),
        (CONFIG_YAML, None),
    ],
)
def test_a_run_ends_by_naming_the_checks_nobody_configured(
    tmp_path: Path, with_test_adapters: None, config: str | None, said: str | None
) -> None:
    """Two columns nothing was looked for in read like two columns with nothing in them.

    One line on stderr, last, and what to write to change it. The exit code and stdout do
    not know about it, and neither do ``--check`` and ``--print``, whose output is consumed.
    """
    write_repo(tmp_path, {"api/orders_list.flow": ORDERS_FLOW, "docs/a.unheardof": "x"})
    if config is not None:
        write_repo(tmp_path, {".omitnix.yaml": config})

    code, out, err = run(["--root", str(tmp_path)])
    assert code == EXIT_OK
    assert "not looked for" not in out
    if said is None:
        assert "not looked for" not in err
    else:
        assert err.splitlines()[-1] == said
        assert err.count("not looked for") == 1

    for options in (["--check"], ["--print", "api/orders_list.flow"]):
        code, _, err = run(["--root", str(tmp_path), *options])
        assert code == EXIT_OK
        assert "not looked for" not in err


def test_the_line_about_unconfigured_checks_names_the_file_that_was_read(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = write_repo(tmp_path / "repo", {"api/weird.flow": "unparsable: yes\n"})
    shared = write_repo(tmp_path / "shared", {"mine.yaml": "fail_on_unknown: true\n"})
    code, _, err = run(["--root", str(root), "--config", str(shared / "mine.yaml")])
    assert code == EXIT_UNKNOWN
    assert "authorization_functions in mine.yaml" in err.splitlines()[-1]


WIDE_INCLUDE = "include:\n  - '**/*.flow'\n  - '**/*.unheardof'\n"

#: A file the ``.flow`` adapter claims and cannot read. The failure half of "not
#: analyzed", as opposed to an extension no adapter claims at all.
UNREADABLE_FLOW = "unparsable: yes\n"


def test_a_file_its_own_adapter_could_not_read_is_named_but_does_not_fail_the_run(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Reported, not punished.

    The file is named and counted; the run still succeeds. Failing by default made every
    repository owe its configuration a written excuse for each unreadable thing, and some
    of those gaps -- a grammar that cannot read valid source of a language its own adapter
    claims -- have no fix the repository could apply. What keeps a gap from hiding is that
    it is printed and written into the documents, and that happens whatever the exit code.
    """
    root = clean_repo(tmp_path)
    write_repo(root, {"api/weird.flow": UNREADABLE_FLOW})
    code, _, err = run(["--root", str(root)])
    assert code == EXIT_OK
    assert "could not read them" in err
    assert "api/weird.flow" in err


def test_files_no_adapter_claims_are_counted_by_extension_and_never_named(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The noise this split exists to remove, and the number it must not remove with it.

    Measured on a real repository: 192 files named one by one, 95 of them ``.md``. The
    extension is the whole fact and repeating it per file buries the one real failure. So
    they are counted by extension on stderr -- and still counted in the coverage line, and
    still in the document by name, because a file nobody looked at is still a file here.
    """
    root = clean_repo(tmp_path)
    for name in ("a.unheardof", "b.unheardof", "c.unheardof"):
        (root / "api" / name).write_text("x", encoding="utf-8")
    # Widen the include patterns so the new extension is discovered rather than filtered.
    write_repo(root, {".omitnix.yaml": WIDE_INCLUDE})

    code, out, err = run(["--root", str(root)])

    assert code == EXIT_OK
    assert "3 unclaimed" in out
    assert "claimed by no adapter" in err
    assert ".unheardof x3" in err
    assert "api/a.unheardof" not in err
    index = json.loads((root / ".omitnix" / "index.json").read_text(encoding="utf-8"))
    assert index["coverage"]["unclaimed"] == 3
    assert "api/a.unheardof" in [record["path"] for record in index["files"]]


def test_a_repository_can_ask_to_fail_on_what_its_adapters_could_not_read(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Strictness stays available to whoever will carry it, and is imposed on nobody."""
    root = clean_repo(tmp_path)
    write_repo(
        root,
        {
            ".omitnix.yaml": CONFIG_YAML + "fail_on_unknown: true\n",
            "api/weird.flow": UNREADABLE_FLOW,
        },
    )
    code, _, err = run(["--root", str(root)])
    assert code == EXIT_UNKNOWN
    assert "api/weird.flow" in err


def test_fail_on_unknown_does_not_fail_a_repository_that_only_has_unclaimed_files(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The strictest setting there is, and prose still does not break the build.

    ``fail_on_unknown`` asks to fail on what this tool could not read. A file no adapter
    claims was not read *and nothing went wrong*: there is no defect for anybody to fix,
    and no configuration to write. Failing here is what turned the strict mode into a
    chore that gets switched off -- and it would fire on this repository's own README.
    """
    root = clean_repo(tmp_path)
    for name in ("a.unheardof", "b.unheardof"):
        (root / "api" / name).write_text("x", encoding="utf-8")
    write_repo(root, {".omitnix.yaml": WIDE_INCLUDE + "fail_on_unknown: true\n"})

    code, out, err = run(["--root", str(root)])

    assert code == EXIT_OK
    assert "2 unclaimed" in out
    assert "claimed by no adapter" in err


def test_generated_document_uses_lf_on_every_platform(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """This document gets committed, so the platform that generated it must not show.

    Written in text mode without an explicit newline, Python would emit CRLF on Windows
    and LF elsewhere, and regenerating on another machine would read as a whole-file diff.
    """
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    assert b"\r\n" not in (root / ".omitnix" / "index.json").read_bytes()


def test_check_is_quiet_when_up_to_date(tmp_path: Path, with_test_adapters: None) -> None:
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    code, out, _ = run(["--root", str(root), "--check"])
    assert code == EXIT_OK
    assert "up to date" in out


def test_check_fails_when_the_source_moved_on(tmp_path: Path, with_test_adapters: None) -> None:
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    (root / "api" / "orders_delete.flow").write_text(
        "summary: Delete an order\nwrites: orders\n", encoding="utf-8"
    )
    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert "out of date" in err
    assert "api/orders_delete.flow" in err


def test_check_fails_on_an_unreadable_file_even_when_the_documents_are_current(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Current and complete are different claims, and --check states both.

    A document that records an unreadable file faithfully is still a document with a hole
    in it, so --check names the hole even when nothing is stale. Whether that also fails
    the job is the repository's call; this is the repository that made it.
    """
    root = clean_repo(tmp_path)
    write_repo(
        root,
        {
            ".omitnix.yaml": CONFIG_YAML + "fail_on_unknown: true\n",
            "api/weird.flow": UNREADABLE_FLOW,
        },
    )

    assert run(["--root", str(root)])[0] == EXIT_UNKNOWN  # generated, and it says so

    code, out, err = run(["--root", str(root), "--check"])
    assert code == EXIT_UNKNOWN
    assert "up to date" in out
    assert "api/weird.flow" in err


def test_check_fails_when_nothing_was_generated_yet(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = clean_repo(tmp_path)
    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert "does not exist" in err


@pytest.mark.parametrize(
    "stored",
    [
        b"[]",
        b'"x"',
        b'{"files": ["api/orders_list.flow"]}',
        b'{"files": [{}]}',
        b'{"files": [{"path": 1}]}',
        b'{"generated": 1}',
        '{"files": []}'.encode("utf-16"),
        b"[" * 100_000 + b"]" * 100_000,
    ],
    ids=["list", "string", "files-of-strings", "entry-without-path", "path-not-text",
         "generated-not-a-mapping", "utf-16", "nested-too-deep"],
)
def test_check_calls_an_index_of_the_wrong_shape_out_of_date(
    tmp_path: Path, with_test_adapters: None, stored: bytes
) -> None:
    """Valid JSON is not the same as an index. Either way the answer is "regenerate",
    the exit code that says so, and never a traceback that reads as exit 1 (unknown)."""
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    (root / ".omitnix" / "index.json").write_bytes(stored)

    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert "could not be read" in err


def test_check_with_files_accepts_the_index_written_for_the_same_files(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """``--files ... --write`` writes an index of a part, and the same ``--files`` is the
    only way to ask whether that index is current."""
    root = clean_repo(tmp_path)
    write_repo(root, {"api/orders_delete.flow": "summary: Delete an order\nwrites: orders\n"})
    part = ["--files", "api/orders_list.flow"]
    assert run(["--root", str(root), "--write", *part])[0] == EXIT_OK
    code, out, err = run(["--root", str(root), "--check", *part])
    assert code == EXIT_OK
    assert "up to date" in out
    assert "--files" not in err


def test_check_with_files_says_what_it_compared_when_they_differ(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Compared with the index of everything, the named files always differ, and "out of
    date" alone sent the reader to regenerate an index that was current."""
    root = clean_repo(tmp_path)
    write_repo(root, {"api/orders_delete.flow": "summary: Delete an order\nwrites: orders\n"})
    assert run(["--root", str(root)])[0] == EXIT_OK
    code, _, err = run(["--root", str(root), "--check", "--files", "api/orders_list.flow"])
    assert code == EXIT_STALE
    assert "only the files given with --files were compared with the whole document" in err
    assert "leave --files out" in err


def test_check_says_when_another_version_wrote_the_index(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Two versions can read the same source differently. "Regenerate" alone sends the
    reader looking for a change in the source that nobody made."""
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    index = root / ".omitnix" / "index.json"
    document = json.loads(index.read_text(encoding="utf-8"))
    document["generated"]["tool"] = "omitnix 0.0.1"

    # On its own a different version is not a difference: the inventory is the same.
    index.write_text(json.dumps(document), encoding="utf-8")
    assert run(["--root", str(root), "--check"])[0] == EXIT_OK

    document["coverage"]["analyzed"] += 1
    index.write_text(json.dumps(document), encoding="utf-8")
    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert "written by omitnix 0.0.1" in err
    assert f"this is omitnix {__version__}" in err

    document["generated"]["tool"] = f"omitnix {__version__}"
    index.write_text(json.dumps(document), encoding="utf-8")
    assert "written by" not in run(["--root", str(root), "--check"])[2]


def test_check_says_when_another_sql_parser_wrote_the_index(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The same omitnix with another sqlglot can name other tables, and an install takes
    the newest sqlglot, so two machines differ without anybody changing the source."""
    pytest.importorskip("sqlglot")
    version = importlib.metadata.version("sqlglot")
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    index = root / ".omitnix" / "index.json"
    document = json.loads(index.read_text(encoding="utf-8"))
    assert document["generated"]["sql_parser"] == f"sqlglot {version}"

    # Only an explanation: on its own it is not a difference.
    document["generated"]["sql_parser"] = "sqlglot 0.0.1"
    index.write_text(json.dumps(document), encoding="utf-8")
    assert run(["--root", str(root), "--check"])[0] == EXIT_OK

    document["coverage"]["analyzed"] += 1
    index.write_text(json.dumps(document), encoding="utf-8")
    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert f"read its SQL with sqlglot 0.0.1 and this run with sqlglot {version}" in err

    # An index from before the version was recorded, and one written by the same version.
    del document["generated"]["sql_parser"]
    index.write_text(json.dumps(document), encoding="utf-8")
    assert "read its SQL" not in run(["--root", str(root), "--check"])[2]
    document["generated"]["sql_parser"] = f"sqlglot {version}"
    index.write_text(json.dumps(document), encoding="utf-8")
    assert "read its SQL" not in run(["--root", str(root), "--check"])[2]


def test_check_without_the_parsers_says_what_to_install_and_not_to_regenerate(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Following "regenerate" here would replace a good index with a nearly empty one."""
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK

    from omitnix.adapters.base import Adapter, AnalysisResult
    from omitnix.registry import discover_adapters

    flow = next(adapter for adapter in discover_adapters() if adapter.name == "flow")
    assert isinstance(flow, Adapter)
    monkeypatch.setattr(
        type(flow),
        "analyze",
        lambda self, request: AnalysisResult.unknown(
            'the flow grammar is not installed. Install it with: pip install "omitnix[flow]"'
        ),
    )
    code, _, err = run(["--root", str(root), "--check"])
    assert code == EXIT_STALE
    assert 'pip install "omitnix[flow]"' in err
    assert "regenerate with" not in err


@pytest.mark.parametrize("encoding", ["cp1252", "cp932", "ascii"])
def test_print_stays_json_on_a_console_that_lacks_the_characters(
    tmp_path: Path, with_test_adapters: None, encoding: str
) -> None:
    """Python writes to a pipe in the machine's code page on Windows. A summary with a
    character outside it ended ``--print`` in a traceback with exit code 1."""
    root = clean_repo(tmp_path)
    summary = "Résumé \u2014 \u6ce8\u6587 \U0001f680"
    write_repo(root, {"api/orders_list.flow": f"summary: {summary}\n"})
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding=encoding)
    code = main(["--root", str(root), "--print", "api/orders_list.flow"], out=out)
    out.flush()
    assert code == EXIT_OK
    assert json.loads(raw.getvalue().decode(encoding))["fields"]["summary"]["value"] == summary


def test_a_path_the_console_cannot_show_does_not_end_the_run(tmp_path: Path) -> None:
    """The document was written, and then the line naming it raised."""
    root = write_repo(tmp_path / "\u6ce8\u6587", {"a.css": "/* Shop styles */\n"})
    done = subprocess.run(
        [sys.executable, "-m", "omitnix", "--root", str(root)],
        cwd=Path(__file__).parent.parent,
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True,
    )
    assert done.returncode == EXIT_OK, done.stderr.decode("utf-8", "replace")
    assert b"wrote" in done.stdout


def test_print_reports_one_file(tmp_path: Path, with_test_adapters: None) -> None:
    root = clean_repo(tmp_path)
    code, out, _ = run(["--root", str(root), "--print", "api/orders_list.flow"])
    assert code == EXIT_OK
    record = json.loads(out)
    assert record["path"] == "api/orders_list.flow"
    assert record["adapter"] == "flow"
    assert record["fields"]["reads"]["value"] == ["customers", "orders"]
    assert record["fields"]["screen_to_api"] == {"state": "out_of_scope"}


def test_print_says_unknown_in_the_record_whatever_the_exit_code(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The record is the answer; the exit code only follows the repository's policy."""
    root = clean_repo(tmp_path)
    write_repo(root, {"api/weird.flow": UNREADABLE_FLOW})
    code, out, _ = run(["--root", str(root), "--print", "api/weird.flow"])
    assert code == EXIT_OK
    assert json.loads(out)["status"] == "unknown"

    write_repo(root, {".omitnix.yaml": CONFIG_YAML + "fail_on_unknown: true\n"})
    code, out, _ = run(["--root", str(root), "--print", "api/weird.flow"])
    assert code == EXIT_UNKNOWN
    assert json.loads(out)["status"] == "unknown"


def test_print_on_an_unclaimed_file_says_so_and_exits_zero(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """Even under ``fail_on_unknown``: nothing tried to read it, so nothing failed."""
    root = clean_repo(tmp_path)
    (root / "api" / "helper.unheardof").write_text("x", encoding="utf-8")
    write_repo(root, {".omitnix.yaml": WIDE_INCLUDE + "fail_on_unknown: true\n"})

    code, out, _ = run(["--root", str(root), "--print", "api/helper.unheardof"])

    assert code == EXIT_OK
    record = json.loads(out)
    assert record["status"] == "unclaimed"
    assert ".unheardof" in record["reason"]


def test_print_on_a_missing_file_is_a_usage_error(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = clean_repo(tmp_path)
    code, _, err = run(["--root", str(root), "--print", "api/nowhere.flow"])
    assert code == EXIT_ERROR
    assert "no such file" in err


def test_print_on_an_extensionless_file_routes_by_its_first_line(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The same question, asked of one file rather than a whole run."""
    root = clean_repo(tmp_path)
    write_repo(
        root,
        {"tools/deploy": "#!/usr/bin/env flowrun\nsummary: Deploy\nreads: orders\n"},
    )
    code, out, _ = run(["--root", str(root), "--print", "tools/deploy"])
    assert code == EXIT_OK
    record = json.loads(out)
    assert record["adapter"] == "flow"
    assert record["status"] == "analyzed"
    assert record["fields"]["reads"]["value"] == ["orders"]


PHP_AUTH_YAML = """
authentication_functions:
  - require_session
authorization_functions:
  - apply_visibility_filter
"""

PHP_TOOL = (
    "#!/usr/bin/env php\n"
    "<?php\n"
    "/**\n * Export orders for the nightly job.\n */\n"
    "$db->query('SELECT id, customer_id FROM orders');\n"
    "$db->query('UPDATE customers SET exported = 1 WHERE exported = 0');\n"
)


def _needs_php() -> None:
    pytest.importorskip("tree_sitter", reason="the PHP adapter needs the tree-sitter binding")
    pytest.importorskip("tree_sitter_php", reason="the PHP adapter needs the PHP grammar")
    pytest.importorskip("sqlglot", reason="the PHP adapter reads SQL with sqlglot")


def test_print_gives_an_extensionless_php_script_the_same_record_as_its_extension(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """``tool`` and ``tool.php`` are one file to the analyzer, once the first line
    names it -- identical except for the path the record is filed under."""
    _needs_php()
    write_repo(
        tmp_path,
        {
            ".omitnix.yaml": PHP_AUTH_YAML,
            "tools/tool": PHP_TOOL,
            "tools/tool.php": PHP_TOOL,
        },
    )

    code, out, _ = run(["--root", str(tmp_path), "--print", "tools/tool"])
    assert code == EXIT_OK
    bare = json.loads(out)
    assert bare["adapter"] == "php"
    assert bare["fields"]["reads"]["value"] == ["orders"]
    assert bare["fields"]["writes"]["value"] == ["customers"]

    code, out, _ = run(["--root", str(tmp_path), "--print", "tools/tool.php"])
    assert code == EXIT_OK
    sibling = json.loads(out)
    assert {**bare, "path": "tools/tool.php"} == sibling


def test_a_table_touched_by_an_extensionless_script_lists_it(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The reason the routing exists: a file nothing claimed could never reach a
    table's ``read_by``, however central it is to that table."""
    _needs_php()
    write_repo(
        tmp_path,
        {".omitnix.yaml": PHP_AUTH_YAML, "tools/tool": PHP_TOOL},
    )

    assert run(["--root", str(tmp_path)])[0] == EXIT_OK
    index = json.loads((tmp_path / ".omitnix" / "index.json").read_text(encoding="utf-8"))
    orders = next(table for table in index["tables"] if table["name"] == "orders")
    assert orders["read_by"] == ["tools/tool"]


def test_partial_run_does_not_overwrite_the_full_index(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK
    before = (root / ".omitnix" / "index.json").read_text(encoding="utf-8")

    code, out, err = run(["--root", str(root), "--files", "api/orders_list.flow"])
    assert code == EXIT_OK
    assert "the document was not written" in err
    assert "Coverage: 1/1 analyzed" in out
    assert (root / ".omitnix" / "index.json").read_text(encoding="utf-8") == before


def test_partial_run_writes_when_asked(tmp_path: Path, with_test_adapters: None) -> None:
    root = clean_repo(tmp_path)
    code, _, _ = run(["--root", str(root), "--files", "api/orders_list.flow", "--write"])
    assert code == EXIT_OK
    payload = json.loads((root / ".omitnix" / "index.json").read_text(encoding="utf-8"))
    assert payload["generated"]["partial"] is True
    assert len(payload["files"]) == 1


def test_a_requested_path_that_was_not_found_is_named(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = clean_repo(tmp_path)
    assert run(["--root", str(root)])[0] == EXIT_OK

    code, out, err = run(
        ["--root", str(root), "--files", "api/orders_list.flow", "api/no_such.flow"]
    )

    # A path that never reached the analysis has to be said out loud. Without it a hook
    # handing over the wrong paths stays green while analyzing nothing.
    assert "no such file under" in err
    assert "api/no_such.flow" in err
    assert "Coverage: 1/1 analyzed" in out
    # Reported, not refused: the exit code is unchanged so existing hooks keep working.
    assert code == EXIT_OK


def test_configuration_nested_too_deep_is_reported_not_raised(
    tmp_path: Path, with_test_adapters: None
) -> None:
    write_repo(tmp_path, {".omitnix.yaml": "include: " + "[" * 5_000 + "]" * 5_000 + "\n"})
    code, _, err = run(["--root", str(tmp_path), "--check", "--all-files"])
    assert code == EXIT_ERROR
    assert "nested deeper" in err


def test_bad_configuration_is_reported_not_raised(tmp_path: Path, with_test_adapters: None) -> None:
    write_repo(tmp_path, {".omitnix.yaml": "excludes: []\n"})
    code, _, err = run(["--root", str(tmp_path)])
    assert code == EXIT_ERROR
    assert "unknown key" in err


# --------------------------------------------------------------------------------------
# Discovery: what git tracks by default, the whole working tree with --all-files
# --------------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_single_repository_run_discovers_only_what_git_tracks_by_default(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The defect this whole change exists to fix, reproduced at unit scale.

    A single-repository run used to walk the filesystem unconditionally, so an untracked
    file (local scratch, a generated file, another tool's droppings) was discovered on
    the machine that happened to hold it and invisible everywhere else -- exactly the gap
    that made `--check` fail in CI against an index generated on a developer's machine.
    """
    root = clean_repo(tmp_path)
    _git_commit(root)
    (root / "api" / "untracked.flow").write_text(ORDERS_FLOW, encoding="utf-8")

    code, out, _ = run(["--root", str(root)])
    assert code == EXIT_OK
    assert "Coverage: 3/3 analyzed" in out
    index = (root / ".omitnix" / "index.json").read_text(encoding="utf-8")
    assert "api/untracked.flow" not in index


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_all_files_walks_a_single_repository_instead_of_asking_git(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """The escape hatch, and it is not workspace-only any more."""
    root = clean_repo(tmp_path)
    _git_commit(root)
    (root / "api" / "untracked.flow").write_text(ORDERS_FLOW, encoding="utf-8")

    code, out, _ = run(["--root", str(root), "--all-files"])
    assert code == EXIT_OK
    assert "Coverage: 4/4 analyzed" in out
    index = (root / ".omitnix" / "index.json").read_text(encoding="utf-8")
    assert "api/untracked.flow" in index


def test_when_git_cannot_answer_the_fallback_is_named_on_stderr(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """"I could not ask git, so I walked the tree" must reach the user, not just the file.

    No repository here is a git working tree (no `.git` is created), so
    `discover_repository_files` falls back to walking and sets a note -- which used to
    reach nowhere in a single-repository run.
    """
    root = clean_repo(tmp_path)
    code, _, err = run(["--root", str(root)])
    assert code == EXIT_OK
    assert "git could not list tracked files" in err


def test_all_files_cannot_be_combined_with_gate(tmp_path: Path) -> None:
    code, _, err = run(["--root", str(tmp_path), "--gate", "--all-files"])
    assert code == EXIT_ERROR
    assert "--all-files cannot be combined with --gate" in err


# --- a root that cannot be indexed -------------------------------------------------


def test_a_root_that_does_not_exist_is_an_error_and_is_not_created(tmp_path: Path) -> None:
    """A mistyped --root used to be created, indexed as empty and reported as a clean run."""
    missing = tmp_path / "typo"
    code, out, err = run(["--root", str(missing)])
    assert code == EXIT_ERROR
    assert "no such directory" in err
    assert out == ""
    assert not missing.exists()


def test_a_root_that_is_a_file_is_an_error(tmp_path: Path) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("not a repository\n", encoding="utf-8")
    code, _, err = run(["--root", str(target)])
    assert code == EXIT_ERROR
    assert "no such directory" in err


def test_an_index_that_cannot_be_written_is_an_error_not_a_traceback(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit code 1 means "a file was unknown"; a failed write must not borrow it."""
    root = clean_repo(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("omitnix.output.tempfile.mkstemp", refuse)
    code, _, err = run(["--root", str(root)])
    assert code == EXIT_ERROR
    assert "could not be written" in err


def test_a_bare_directory_name_excludes_the_same_files_however_they_are_found(
    tmp_path: Path, with_test_adapters: None
) -> None:
    """``exclude: [gen]`` dropped ``gen/`` from a walk but kept it in git's file list."""
    root = clean_repo(tmp_path)
    write_repo(root, {"gen/made.flow": ORDERS_FLOW, "gen/deep/made.flow": ORDERS_FLOW})
    config = root / ".omitnix.yaml"
    config.write_text(
        config.read_text(encoding="utf-8") + "exclude:\n  - gen\n", encoding="utf-8"
    )
    _git_commit(root)

    def indexed(*flags: str) -> list[str]:
        assert run(["--root", str(root), *flags])[0] == EXIT_OK
        document = json.loads((root / ".omitnix" / "index.json").read_text(encoding="utf-8"))
        return sorted(record["path"] for record in document["files"])

    tracked = indexed()
    assert tracked == indexed("--all-files")
    assert not [path for path in tracked if path.startswith("gen/")]
