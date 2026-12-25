"""Include and exclude pattern matching, including when a directory may be skipped.

Pruning a directory is an optimisation, and a wrong one would drop files without saying
so -- the single failure this tool exists to prevent. So the pruning cases are here in
full: a recursive pattern may prune, a pattern covering only direct children may not.
"""

from __future__ import annotations

import pytest

from omitnix.errors import ConfigError
from omitnix.globs import directory_is_pruned, glob_match, is_excluded, normalize


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**/*", "api/orders.flow", True),
        ("**/*.flow", "api/orders.flow", True),
        ("**/*.flow", "orders.flow", True),
        ("*.flow", "api/orders.flow", False),
        ("api/*.flow", "api/orders.flow", True),
        ("api/*.flow", "api/nested/orders.flow", False),
        ("api/**/*.flow", "api/nested/deep/orders.flow", True),
        ("**/vendor/**", "vendor/lib/thing.flow", True),
        ("**/vendor/**", "app/vendor/lib/thing.flow", True),
        ("**/vendor/**", "app/vendored/thing.flow", False),
        ("**/node_modules/**", "web/node_modules/pkg/index.flow", True),
        ("report_?.flow", "report_1.flow", True),
        ("report_[0-9].flow", "report_7.flow", True),
        ("report_[!0-9].flow", "report_7.flow", False),
    ],
)
def test_glob_match(pattern: str, path: str, expected: bool) -> None:
    assert glob_match(pattern, path) is expected


def test_normalize_accepts_windows_separators() -> None:
    assert normalize(r".\api\orders.flow") == "api/orders.flow"


def test_directory_is_pruned_only_on_recursive_patterns() -> None:
    exclude = ("**/vendor/**", "**/node_modules/**")
    assert directory_is_pruned(exclude, "vendor")
    assert directory_is_pruned(exclude, "app/vendor")
    assert directory_is_pruned(exclude, "web/node_modules")
    assert not directory_is_pruned(exclude, "app")


def test_directory_is_not_pruned_when_only_direct_children_are_excluded() -> None:
    # 'build/*' excludes direct children only, so the subtree must still be walked --
    # pruning it would drop files silently, which is the one thing this tool forbids.
    assert not directory_is_pruned(("build/*",), "build")
    # Nor does it name the directories it finds there. Taken as naming them, everything
    # below a direct child left the index with nothing said.
    assert not directory_is_pruned(("build/*",), "build/sub")
    assert not is_excluded(("build/*",), "build/sub/orders.flow")
    assert not is_excluded(("*",), "api/orders.flow")
    assert is_excluded(("build/*",), "build/orders.flow")


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("gen", "gen/deep/a.flow"),
        ("**/gen", "api/gen/a.flow"),
        ("*.egg-info", "shop.egg-info/deep/a.flow"),
        ("build-?", "build-1/a.flow"),
        ("build/**", "build/sub/deep/a.flow"),
        ("**", "api/orders.flow"),
    ],
)
def test_a_pattern_that_names_a_directory_excludes_what_is_under_it(
    pattern: str, path: str
) -> None:
    assert is_excluded((pattern,), path)


def test_a_pattern_that_cannot_be_read_is_a_configuration_error() -> None:
    """It comes from a repository's configuration, so it must not end a run in a
    traceback with exit code 1, which means "a file was unknown"."""
    with pytest.raises(ConfigError, match=r"\[z-a\]\.flow"):
        glob_match("[z-a].flow", "a.flow")


@pytest.mark.filterwarnings("error")
def test_a_bracket_expression_holds_characters_and_nothing_else() -> None:
    """``[[`` and ``&&`` may come to mean more to ``re``; here they are characters."""
    assert glob_match("report_[[a].flow", "report_[.flow")
    assert glob_match("report_[&&~~||a].flow", "report_&.flow")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("gen/a.flow", True),
        ("gen/deep/b.flow", True),
        ("api/gen/c.flow", False),
        ("generated.flow", False),
        ("vendor/lib/x.flow", True),
        ("api/orders.flow", False),
        ("root.log", True),
        ("api/nested.log", False),
    ],
)
def test_a_file_under_an_excluded_directory_is_excluded(path: str, expected: bool) -> None:
    """The walk prunes a directory an exclude pattern names; a file list has to agree."""
    assert is_excluded(("gen", "vendor/**", "*.log"), path) is expected
