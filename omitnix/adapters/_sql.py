"""Reading table names out of a SQL string.

There is no SQL parser here and there must never be one: sqlglot does the parsing, and
this module only decides which of the tables it found are read and which are written.

The distinction this module exists to protect is between *a table we saw* and *a table we
could not see*. A statement assembled at run time still usually shows some of its tables,
so the caller gets both the names and a flag saying the statement was incomplete. Dropping
either half would turn a partial reading into a confident blank.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass

#: Substituted for every run-time hole (an interpolated variable, a concatenated
#: expression, a printf conversion) so that the surrounding SQL still parses. A table
#: that resolves to this name is a table whose name is chosen at run time.
PLACEHOLDER = "omitnix_placeholder"

#: What may stand in front of a statement: blanks, an opening bracket, and comments.
#: Possessive, so an unfinished ``/*`` is tried once and given up.
_LEADING = re.compile(r"(?:[\s(;]|/\*[\s\S]*?\*/|(?:--|\#)[^\n]*(?:\n|\Z))*+")

#: A query has to open with a DML keyword *and* reach that keyword's own clause.
#:
#: Testing for a keyword and a clause independently is not enough, because English hits
#: both: "Update your profile from the settings page" and "Delete an order from the list"
#: are a user-facing label and a heading, and sqlglot will happily read a table name out
#: of the second one. Pairing each keyword with the clause that must follow it rejects
#: both while still accepting lower-case SQL.
#:
#: The deliberate cost: MySQL's multi-table ``DELETE t1 FROM t1 JOIN t2`` does not match,
#: so it is not recognised as SQL at all. Widening the DELETE branch to allow a table
#: list before FROM is exactly what lets the prose back in.
#:
#: The distance between the two is not limited. A column list is as long as it is, and a
#: limit made a long statement vanish without a reason; prose of that length does not
#: survive sqlglot. The pattern is tried at one position only, so the cost stays linear.
_SQL_SHAPE = re.compile(
    r"""(
          SELECT\b[\s\S]*?\bFROM\b
        | (?:INSERT|REPLACE)\s+(?:\w+\s+){0,3}?INTO\b
        | UPDATE\b[\s\S]*?\bSET\b
        | DELETE\s+(?:LOW_PRIORITY\s+|QUICK\s+|IGNORE\s+)*FROM\b
        | WITH\b[\s\S]*?\bAS\s*\(
    )""",
    re.IGNORECASE | re.VERBOSE,
)

#: A statement that makes, changes or drops a table, in upper case only.
#:
#: The keywords open error messages and documentation at least as often as statements --
#: "DROP TABLE is not allowed", "ALTER TABLE cannot run in a transaction" -- and nothing
#: like :data:`_CLAUSE_EVIDENCE` tells a lower-case one from prose. So the name has to be
#: followed by what the statement goes on with: a column list or a query for CREATE, an
#: action for ALTER, nothing more for DROP.
#:
#: What still gets through is a message with one word after ``DROP TABLE``; it has the
#: shape of the commonest real statement. ``CASCADE`` and its like are not that word: they
#: follow a name.
_NAME_PART = r"""(?:`[^`]*+`|"[^"]*+"|\[[^\]]*+\]|[\w$\#@]++)"""
_NAME = rf"{_NAME_PART}(?:\s*+\.\s*+{_NAME_PART})*+"
_GAP = r"(?:\s|--[^\n]*+\n|/\*[\s\S]*?\*/)*+"
_DDL_SHAPE = re.compile(
    rf"""(?:
          CREATE\s++(?:OR\s++REPLACE\s++)?+
          (?:(?:GLOBAL|LOCAL|TEMP|TEMPORARY|UNLOGGED|EXTERNAL|VIRTUAL)\s++)*+
          TABLE\s++(?:IF\s++NOT\s++EXISTS\s++)?+(?!AS\b){_NAME}{_GAP}
          (?:\(|(?:AS|LIKE|SELECT|CLONE)\b|WITH\s*+\(|PARTITION\s++OF\b
             |ENGINE\s*+=|ON\s++(?:CLUSTER|COMMIT)\b
             |USING\s++\w++\s*+(?:\(|;|\Z)|{PLACEHOLDER})
        | ALTER\s++TABLE\s++(?:IF\s++EXISTS\s++)?+(?:ONLY\s++)?+{_NAME}\s++
          (?:(?:ADD|ALTER|ATTACH|AUTO_INCREMENT|CHANGE|CLUSTER|COMMENT|CONVERT|DETACH|DISABLE
               |DROP|ENABLE|ENGINE|FORCE|INHERIT|MODIFY|NO|ORDER|OWNER|RENAME|REORGANIZE
               |REPLICA|SET|TRUNCATE|VALIDATE|WITH|{PLACEHOLDER}
               |COLLATE|EXCHANGE|NOCHECK|REBUILD|RESET|SWITCH|(?:DEFAULT\s++)?+CHARACTER\s++SET
               |CHECK\s++CONSTRAINT|PARTITION\s++BY|(?:DISCARD|IMPORT)\s++TABLESPACE)\b
             |[A-Z_]++\s*+=)
        | DROP\s++(?:TEMPORARY\s++)?+TABLE\s++(?:IF\s++EXISTS\s++)?+
          (?!(?:CASCADE|RESTRICT|PURGE|IF)\b){_NAME}(?:\s*+,\s*+{_NAME})*+\s*+
          (?:CASCADE\b|RESTRICT\b|PURGE\b|{PLACEHOLDER}|;|--|/\*|\Z)
    )""",
    re.VERBOSE,
)

#: The opening keyword written the way SQL is conventionally written in source.
_UPPERCASE_OPENER = re.compile(
    r"(SELECT|INSERT|UPDATE|DELETE|REPLACE|WITH|CREATE|ALTER|DROP)\b"
)

#: Something only a query tends to carry. Required of a candidate whose keyword is not
#: upper-case, because "select the item from the shelf" matches the SELECT ... FROM shape
#: and sqlglot will read "shelf" out of it as a table. A phantom row in the reverse index
#: is worse than the cost of this test, which is that fully lower-case SQL with no clause
#: at all ("select id from orders") is not recognised.
_CLAUSE_EVIDENCE = re.compile(
    r"\b(WHERE|JOIN|VALUES|LIMIT|OFFSET|HAVING|UNION|DISTINCT|GROUP\s+BY|ORDER\s+BY)\b",
    re.IGNORECASE,
)

#: printf conversions, which make a string a template rather than a statement.
#:
#: The quantifiers are possessive. ``0`` is both a flag and a width digit, so with
#: ordinary ones a ``%`` followed by a long run of zeros and no conversion letter was
#: retried at every split of the run -- quadratic in its length, and this pattern runs on
#: every string in a file before anything decides whether the string is SQL. Giving
#: nothing back changes no match: the conversion letters are neither flags nor digits.
FORMAT_SPEC = re.compile(r"%(?:\d++\$)?[-+ 0#']*+[\d.]*+[bcdeEfFgGosuxX%]")

#: A hole written directly against a name: ``wp_{$suffix}``, ``orders_%s``. Spaced off
#: like any other hole, it reads as the visible prefix aliased to the placeholder, and the
#: prefix becomes a table nobody has.
_HOLE_AFTER_NAME = re.compile(rf"(?<=[A-Za-z0-9_]) {PLACEHOLDER}")
_HOLE_BEFORE_NAME = re.compile(rf"{PLACEHOLDER} (?=[A-Za-z0-9_])")

__all__ = [
    "PLACEHOLDER",
    "FORMAT_SPEC",
    "SqlReading",
    "attach_holes",
    "looks_like_sql",
    "reads_as_written_sql",
    "read_sql",
]


def attach_holes(text: str) -> str:
    """Join a run-time hole to the name it was written against.

    Holes are substituted as `` omitnix_placeholder `` so that one standing alone still
    parses. Where the source put no space between a hole and an identifier, the value
    becomes part of that identifier at run time, so the space added around the hole is
    taken out again: ``wp_ omitnix_placeholder`` becomes ``wp_omitnix_placeholder``, which
    :func:`read_sql` knows is a name chosen at run time. Whitespace that was in the source
    is kept, so ``"FROM orders " . $where`` still reads ``orders``.
    """
    return _HOLE_BEFORE_NAME.sub(PLACEHOLDER, _HOLE_AFTER_NAME.sub(PLACEHOLDER, text))


@dataclass(frozen=True, slots=True)
class SqlReading:
    """What one SQL string turned out to say."""

    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    #: sqlglot understood the statement. False means the tables below are all we have.
    parsed: bool = False
    #: A ``SELECT *``: the tables are known, the columns are not.
    select_star: bool = False
    #: At least one table name was a run-time hole rather than an identifier.
    dynamic_table: bool = False
    #: Statements sqlglot accepted only as an opaque command, so their tables are lost.
    #: ``parsed`` is still True for these -- the file was read -- which is exactly why the
    #: count has to be reported: otherwise a statement nobody could read looks like a
    #: statement that touches no table.
    unsupported: int = 0


def _after_leading(text: str) -> int:
    """Where the statement itself starts. A comment in front of it names a query, or
    carries a hint or a trace id, and does not make it something other than SQL."""
    match = _LEADING.match(text)
    return match.end() if match is not None else 0


def reads_as_written_sql(text: str) -> bool:
    """Whether the opening keyword is upper-case, the way source code writes SQL.

    Used to decide whether a string the parser refused is worth reporting: prose that
    sqlglot cannot read is not a finding, it is prose.
    """
    return bool(_UPPERCASE_OPENER.match(text, _after_leading(text)))


def looks_like_sql(text: str) -> bool:
    """Whether a string literal is worth handing to the SQL parser at all."""
    start = _after_leading(text)
    if _DDL_SHAPE.match(text, start):
        return True
    if not _SQL_SHAPE.match(text, start):
        return False
    return reads_as_written_sql(text) or bool(_CLAUSE_EVIDENCE.search(text))


@contextlib.contextmanager
def _quiet_sqlglot() -> Iterator[None]:
    """Silence sqlglot's per-statement fallback warnings while one string is parsed.

    sqlglot logs a warning every time it falls back to an opaque command, with no file
    name. A repository of vendor SQL would print thousands of them and bury this tool's
    own output. Nothing is lost by silencing them: the same fallbacks are counted and
    reported as ``sql_unsupported``, which is a finding in the document rather than a line
    in a log.
    """
    logger = logging.getLogger("sqlglot")
    previous = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(previous)


def _parse(sql: str):
    r"""Parse with sqlglot, falling back to the MySQL dialect and then to SQLite's.

    The default dialect rejects MySQL's backtick quoting, which is exactly the quoting
    style a PHP codebase is most likely to use. SQLite allows backticks too, and there a
    backslash is an ordinary character: ``ESCAPE '\'`` is a whole string to it and an
    unfinished one to MySQL. A later try costs nothing when an earlier one succeeded.
    """
    import sqlglot

    for dialect in (None, "mysql", "sqlite"):
        try:
            with _quiet_sqlglot():
                statements = sqlglot.parse(sql, read=dialect)
        except Exception:  # noqa: BLE001 - sqlglot raises several unrelated types
            continue
        if any(statement is not None for statement in statements):
            return [
                read
                for statement in statements
                for read in (_mysql_reading(statement) or [statement])
            ]
    return None


def _mysql_reading(statement):
    """What MySQL's dialect makes of a statement read only as an opaque command, or None.

    The default dialect does not refuse MySQL's own DDL -- ``CREATE TABLE`` with backticks,
    ``KEY`` and ``ENGINE=InnoDB``, ``ALTER TABLE ... CHANGE`` -- it hands back a command, so
    nothing else was tried and every table of a MySQL dump was missing. Only that one
    statement is read again: MySQL takes a name in double quotes for a string, and would
    lose tables from the statements around it.

    Taken only when it names a table, and only when nothing in it is still opaque.
    ``SHOW COLUMNS FROM orders`` is a statement MySQL's dialect knows and whose table it
    does not give, and the body of a procedure can hold a command (``REPLACE INTO orders``)
    under a statement that was read. Both have to stay unsupported.
    """
    import sqlglot
    from sqlglot import expressions as exp

    if not isinstance(statement, exp.Command):
        return None
    try:
        with _quiet_sqlglot():
            again = sqlglot.parse(statement.sql(), read="mysql")
    except Exception:  # noqa: BLE001 - see _parse
        return None
    if any(read is None or read.find(exp.Command, exp.Show) for read in again):
        return None
    return again if any(read.find(exp.Table) for read in again) else None


#: Where each kind of DDL statement keeps the object it acts on. Measured against
#: sqlglot 30.18.0 rather than assumed: ``DROP`` puts its target under ``tables`` and
#: ``TRUNCATE`` under ``expressions``. ``CREATE`` and ``ALTER`` use ``this``, which can
#: hold more than the target, so they are read by name instead.
_DDL_TARGET_ARGS = ("this", "tables", "expressions")


def _tables_under(value, exp) -> list:
    if isinstance(value, exp.Expression):
        return list(value.find_all(exp.Table))
    if isinstance(value, list):
        return [table for item in value for table in _tables_under(item, exp)]
    return []


#: The kinds of object a DDL statement can name that hold the rows this index is about.
#: sqlglot wraps the name of every other kind -- an index, a constraint, a sequence, a
#: function, a database -- in the same node it uses for a table.
_TABLE_KINDS = frozenset({"TABLE", "VIEW"})


def _names_tables(statement) -> bool:
    kind = statement.args.get("kind")
    return not isinstance(kind, str) or kind.upper() in _TABLE_KINDS


def _created_object(statement, exp):
    """The one name a CREATE makes. Everything else under it -- the table a foreign key
    points at, the source of a ``LIKE`` -- is something the statement refers to."""
    target = statement.this
    while isinstance(target, exp.Schema):
        target = target.this
    if isinstance(target, exp.Index):
        return target.args.get("table")
    if isinstance(target, exp.UserDefinedFunction):
        target = target.this
    return target if isinstance(target, exp.Table) else None


def _not_tables(statement, exp) -> set[int]:
    """The names in a statement that sqlglot writes down as tables and that are not.

    ``ALTER TABLE customers DROP INDEX by_name`` holds two "tables", and only one of them
    is one. Listing the other puts a row in the reverse index for a table nobody has.
    """
    found: set[int] = set()

    def drop(table) -> None:
        if isinstance(table, exp.Table):
            found.add(id(table))

    for node in statement.find_all(
        exp.Use, exp.Create, exp.Alter, exp.Drop, exp.Comment, exp.Grant, exp.Revoke
    ):
        if isinstance(node, exp.Use):
            drop(node.this)
        elif isinstance(node, exp.Comment | exp.Grant | exp.Revoke):
            # GRANT ... ON orders has no kind, and means a table.
            if not _names_tables(node):
                for key in ("this", "securable"):
                    found.update(id(table) for table in _tables_under(node.args.get(key), exp))
        elif isinstance(node, exp.Create):
            if not _names_tables(node) and not isinstance(node.this, exp.Index):
                drop(_created_object(node, exp))
        elif isinstance(node, exp.Alter):
            if not _names_tables(node):
                drop(node.this)
                for rename in node.find_all(exp.AlterRename):
                    drop(rename.this)
        elif not _names_tables(node) or isinstance(node.parent, exp.Alter):
            for table in node.args.get("tables") or ():
                drop(table)
            drop(node.this)
    return found


def _dropped_from(statement, exp):
    """The table in ``DROP INDEX by_name ON customers``, or None.

    ``CREATE INDEX ... ON customers`` writes ``customers``, so taking the index away does.
    sqlglot 30.18.0 keeps the name as a bare identifier and 30.41.0 as a table.
    """
    if not isinstance(statement, exp.Drop) or _names_tables(statement):
        return None
    clause = statement.args.get("cluster")
    if isinstance(clause, exp.OnProperty) and isinstance(clause.this, exp.Identifier | exp.Table):
        return clause.this
    return None


def _write_targets(statement, exp) -> set[int]:
    """The tables a statement writes to, identified by node identity.

    Identity rather than name: ``INSERT INTO orders SELECT ... FROM orders`` reads and
    writes the same name, and collapsing the two would lose one of them.

    DDL counts as a write. A migration that creates, alters, drops or truncates a table is
    the strongest possible statement that a file touches it, and leaving it out would file
    the migration under "reads" -- or, for ``DROP``, under nothing at all. The read side of
    a DDL statement survives: ``CREATE VIEW recent AS SELECT ... FROM orders`` keeps its
    target under ``this`` and its query under ``expression``, so ``orders`` stays a read,
    and so does the table a foreign key points at.

    The whole statement is searched, not only its top: ``WITH gone AS (DELETE FROM orders
    ... RETURNING id) INSERT INTO ...`` changes two tables, and the body of a procedure can
    drop one.
    """
    targets: set[int] = set()

    for change in statement.find_all(exp.Insert, exp.Update, exp.Delete, exp.Merge):
        target = change.this
        if target is None:
            continue
        table = target if isinstance(target, exp.Table) else target.find(exp.Table)
        if table is not None:
            targets.add(id(table))

    for change in statement.find_all(
        exp.Create, exp.Alter, exp.Copy, exp.Drop, exp.TruncateTable
    ):
        if isinstance(change, exp.Create):
            targets.add(id(_created_object(change, exp)))
            # CREATE TRIGGER ... ON orders changes what a write to orders does.
            targets.update(
                id(trigger.args.get("table")) for trigger in change.find_all(exp.TriggerProperties)
            )
        elif isinstance(change, exp.Alter):
            targets.add(id(change.this))
            targets.update(id(rename.this) for rename in change.find_all(exp.AlterRename))
        elif isinstance(change, exp.Copy):
            # ``kind`` is True for COPY ... FROM, which loads the table.
            if change.args.get("kind") is True:
                targets.update(id(table) for table in _tables_under(change.this, exp))
        else:
            targets.update(
                id(table)
                for key in _DDL_TARGET_ARGS
                for table in _tables_under(change.args.get(key), exp)
            )
            targets.add(id(_dropped_from(change, exp)))

    return targets


def _query_names(statement, exp) -> set[str]:
    """Every name a ``WITH`` in the statement defines."""
    return {
        definition.alias_or_name.casefold()
        for clause in statement.find_all(exp.With)
        for definition in clause.expressions
    }


class _QueryScopes:
    """Whether a name means a ``WITH`` query rather than a table, asked of one statement.

    Asked only of a name some ``WITH`` defines (see :func:`_query_names`).

    Decided by where it stands. Inside ``WITH orders AS (SELECT ... FROM orders)`` the name
    is still the table, and outside it is the query; taking every ``orders`` in the
    statement for the query made a statement that reads a table read as one that reads
    none. A definition sees the ones before it, and itself only when it is recursive:
    either the statement says ``RECURSIVE``, or -- in the dialects that have no such word
    -- the name is used in the part after ``UNION``.

    The branches of a long ``UNION`` are nested as deep as the ``UNION`` is long, so the
    way up from a name is remembered: each node of the statement is climbed through once,
    however many names stand below it.
    """

    def __init__(self, exp) -> None:
        self._exp = exp
        #: node -> (the nearest node at or above it that is a definition or carries a
        #: ``WITH``, whether the way there leaves a later part of a ``UNION``).
        self._up: dict[int, tuple[object, bool]] = {}

    def _with_of(self, node):
        return next(
            (value for value in node.args.values() if isinstance(value, self._exp.With)), None
        )

    def _leaves_later_part(self, node) -> bool:
        return isinstance(node.parent, self._exp.SetOperation) and node.arg_key == "expression"

    def _climb(self, node) -> tuple[object, bool]:
        """:attr:`_up` for one node. ``(None, ...)`` when nothing above it matters."""
        passed = []
        while node is not None and id(node) not in self._up:
            if isinstance(node, self._exp.CTE) or self._with_of(node) is not None:
                self._up[id(node)] = (node, False)
                break
            passed.append(node)
            node = node.parent
        stop, later = self._up[id(node)] if node is not None else (None, False)
        for node in reversed(passed):
            later = later or self._leaves_later_part(node)
            self._up[id(node)] = (stop, later)
        return stop, later

    def is_query_name(self, table) -> bool:
        exp = self._exp
        if table.args.get("db") is not None:
            return False
        if isinstance(table.parent, exp.Insert) or (
            isinstance(table.parent, exp.Schema) and isinstance(table.parent.parent, exp.Insert)
        ):
            return False  # what an INSERT fills is a table
        name = table.name.casefold()

        inside = None  # the definition being climbed out of
        in_later_part = False  # whether the name is in it after its first ``UNION``
        node = table
        while node is not None:
            node, later = self._climb(node)
            in_later_part = in_later_part or later
            if node is None:
                break
            if isinstance(node, exp.CTE):
                inside = node
                node = node.parent
                if isinstance(node, exp.With):
                    node = node.parent
                if node is None:
                    break
            clause = self._with_of(node)
            if clause is not None:
                for definition in clause.expressions:
                    own = definition is inside
                    if own and not (clause.args.get("recursive") or in_later_part):
                        break
                    if definition.alias_or_name.casefold() == name:
                        return True
                    if own and not clause.args.get("recursive"):
                        break
            inside = None
            in_later_part = in_later_part or self._leaves_later_part(node)
            node = node.parent
        return False


def _selects_star(statement, exp) -> bool:
    for select in statement.find_all(exp.Select):
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                return True
            if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
                return True
    return False


def read_sql(sql: str) -> SqlReading:
    """Read one SQL statement (or several, separated by ``;``)."""
    from sqlglot import expressions as exp

    statements = _parse(sql)
    if statements is None:
        return SqlReading(parsed=False)

    reads: set[str] = set()
    writes: set[str] = set()
    select_star = False
    dynamic_table = False
    unsupported = 0

    for statement in statements:
        if statement is None:
            continue
        if isinstance(statement, exp.Command):
            # sqlglot understood the statement's opening keyword and nothing else. It
            # holds no tables, so it must be counted rather than passed over: a file whose
            # every statement lands here would otherwise read as a file with no tables.
            unsupported += 1
            continue
        targets = _write_targets(statement, exp)
        not_tables = _not_tables(statement, exp)
        named = list(statement.find_all(exp.Table))
        query_names = _query_names(statement, exp)
        scopes = _QueryScopes(exp)
        named.extend(
            table
            for drop in statement.find_all(exp.Drop)
            if isinstance(table := _dropped_from(drop, exp), exp.Identifier)
        )

        for table in named:
            name = table.name
            if not name or id(table) in not_tables:
                continue
            if name.casefold() in query_names and scopes.is_query_name(table):
                continue
            if PLACEHOLDER in name:
                # The whole name, or part of it (see attach_holes), is a run-time value.
                dynamic_table = True
                continue
            (writes if id(table) in targets else reads).add(name)

        select_star = select_star or _selects_star(statement, exp)

    return SqlReading(
        reads=tuple(sorted(reads)),
        writes=tuple(sorted(writes)),
        parsed=True,
        select_star=select_star,
        dynamic_table=dynamic_table,
        unsupported=unsupported,
    )
