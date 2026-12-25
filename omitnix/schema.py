"""Schema snapshot input.

omitnix never connects to a database. When a repository wants table names it does not
touch in source (to show that nothing was observed to reference them), it points at a
JSON snapshot produced by another tool, such as ``tbls out -t json``.
"""

from __future__ import annotations

import json
from collections import Counter
from functools import lru_cache
from pathlib import Path, PurePath

from .errors import ConfigError
from .links import LeadsOutside, locate

__all__ = ["load_schema_tables", "snapshot_name"]

def load_schema_tables(root: Path, snapshot: str) -> frozenset[str]:
    """Table names from a snapshot. A configured but unusable snapshot is an error.

    ``snapshot`` comes from the scanned repository's configuration, so it may only name a
    file of that repository: a path that reaches outside ``root``, through ``..`` or
    through a link, is refused before anything outside is touched.
    """
    path = root / snapshot
    try:
        # The root is the scanning person's own choice, so resolving it is safe; only
        # what the repository's setting adds to it is walked with care.
        resolved = root.resolve()
        located = locate(resolved, PurePath(snapshot).parts)
    except LeadsOutside:
        raise ConfigError(
            f"schema_snapshot leads outside the repository: {path}. "
            "Copy the snapshot into the repository and point at the copy."
        ) from None
    if located is None or located == resolved or not located.is_file():
        raise ConfigError(f"schema_snapshot not found: {path}")
    try:
        payload = json.loads(located.read_text(encoding="utf-8"))
    # ValueError covers broken JSON and a file that is not UTF-8 text; RecursionError is
    # JSON nested deeper than the reader can follow.
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError(f"schema_snapshot could not be read as JSON: {path}: {exc}") from exc

    tables = payload.get("tables") if isinstance(payload, dict) else None
    if not isinstance(tables, list):
        raise ConfigError(
            f"schema_snapshot has no 'tables' array: {path}. "
            "Expected the JSON shape produced by tbls (tbls out -t json)."
        )

    names: set[str] = set()
    for entry in tables:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            names.add(entry["name"])
        elif isinstance(entry, str):
            names.add(entry)
        else:
            raise ConfigError(f"schema_snapshot has a table entry without a name: {path}")
    return frozenset(names)


@lru_cache(maxsize=8)
def _by_last_name(schema_tables: frozenset[str]) -> dict[str, str]:
    """The snapshot's names by their last part, where only one name ends in it."""
    last = {name: name.rpartition(".")[2] for name in schema_tables}
    counts = Counter(last.values())
    return {short: name for name, short in last.items() if counts[short] == 1}


def snapshot_name(table: str, schema_tables: frozenset[str]) -> str | None:
    """What the snapshot calls a table named in source, or None when it has no such table.

    A snapshot of PostgreSQL says ``public.orders`` and source says ``orders``, and an
    adapter records the last name only. They are one table when a single name in the
    snapshot ends in it. When two schemas have an ``orders``, nothing says which one the
    source means, and joining it to either would be a guess.
    """
    if table in schema_tables:
        return table
    return _by_last_name(schema_tables).get(table)
