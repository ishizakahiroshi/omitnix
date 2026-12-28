"""A link that leads out of the repository is never followed, not even to look at it.

Following a link is what makes the connection: asking whether ``//host/share/x`` is a file
already contacts that host. So these tests do not look at what a run read. They stand in
front of every call that would reach the disk, work out from the text of the links where
the call would end up, and write down each one that would have left the repository.

Nothing here contacts anything. The host is one that cannot exist, and a call that would
have gone to it is turned away before it is made.
"""

from __future__ import annotations

import builtins
import errno
import io
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from omitnix.analyze import analyze_file, build_report
from omitnix.cli import EXIT_ERROR, EXIT_OK, EXIT_STALE, EXIT_UNKNOWN, main
from omitnix.config import load_config
from omitnix.errors import ConfigError, OmitnixError
from omitnix.links import LinkCheck
from omitnix.model import Status
from omitnix.output import write_document
from omitnix.registry import build_adapter_set
from omitnix.workspace import discover_repositories, run_workspace, survey_repository

from .conftest import ORDERS_FLOW, write_repo

HOST = "files.example.invalid"
SHARE = f"//{HOST}/share"
OUTSIDE = "path resolves outside the repository; not read"
CONFIG_YAML = """
authentication_functions:
  - require_session
authorization_functions:
  - apply_visibility_filter
"""

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
on_windows = pytest.mark.skipif(os.name != "nt", reason="a form only Windows has")


# --------------------------------------------------------------------------------------
# Making links
# --------------------------------------------------------------------------------------


def make_link(link: Path, target: str | Path, *, directory: bool = True) -> None:
    """A symbolic link, whether or not anything is at the other end.

    ``directory`` is true by default because Python on Windows otherwise looks at the
    target to find out which kind of link to make. Windows does not follow a relative link
    written with ``/``, so the target is written the way the system writes it.
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(str(target).replace("/", os.sep), link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform dependent
        pytest.skip(f"symbolic links cannot be created here: {exc}")


def make_junction(link: Path, target: Path) -> None:
    import _winapi  # type: ignore[import-not-found]

    link.parent.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))


def literal(path: str | Path) -> str:
    """The form of a local path in which Windows takes every name as it is written."""
    text = str(path)
    return text if os.name != "nt" or text.startswith("\\\\") else "\\\\?\\" + text


def commit(root: Path) -> Path:
    for command in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "tests@example.invalid"],
        ["git", "config", "user.name", "omitnix tests"],
        ["git", "config", "commit.gpgsign", "false"],
        ["git", "config", "core.symlinks", "true"],
        ["git", "add", "-A"],
        ["git", "commit", "-q", "-m", "baseline"],
    ):
        subprocess.run(command, cwd=root, check=True, capture_output=True, text=True)
    return root


# --------------------------------------------------------------------------------------
# Standing in front of the disk
# --------------------------------------------------------------------------------------

_JUNCTION = 0xA0000003


class _Entry:
    """An ``os.DirEntry`` whose answers about a link's target go through the watch."""

    def __init__(self, entry: os.DirEntry[str], watch: Watch) -> None:
        self._entry, self._watch = entry, watch
        self.name, self.path = entry.name, entry.path

    def __fspath__(self) -> str:
        return self.path

    def is_symlink(self) -> bool:
        return self._entry.is_symlink()

    def is_junction(self) -> bool:
        return self._entry.is_junction()

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        if follow_symlinks and self._watch.leaves("DirEntry.is_dir", self.path):
            return False
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        if follow_symlinks and self._watch.leaves("DirEntry.is_file", self.path):
            return False
        return self._entry.is_file(follow_symlinks=follow_symlinks)

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        if follow_symlinks:
            self._watch.stop("DirEntry.stat", self.path)
        return self._entry.stat(follow_symlinks=follow_symlinks)


class _Entries:
    def __init__(self, entries, watch: Watch) -> None:  # type: ignore[no-untyped-def]
        self._entries, self._watch = entries, watch

    def __iter__(self):  # type: ignore[no-untyped-def]
        return (_Entry(entry, self._watch) for entry in self._entries)

    def __enter__(self) -> _Entries:
        return self

    def __exit__(self, *_: object) -> None:
        self._entries.close()


class Watch:
    """Every call that would have reached a path with ``marker`` in it.

    The call is not made. The caller is told there is nothing there, which is what an
    unreachable host looks like, so a run under test goes on and all of its calls show.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
        self.marker = marker
        self.touched: list[str] = []
        self._lstat, self._readlink = os.lstat, os.readlink

        for owner, name in (
            (os, "stat"),
            (os, "open"),
            (os, "listdir"),
            (os, "mkdir"),
            (os.path, "realpath"),
            (os.path, "getsize"),
            (io, "open"),
            (builtins, "open"),
        ):
            monkeypatch.setattr(owner, name, self._stopping(name, getattr(owner, name)))
        for name in ("isfile", "isdir", "exists"):
            monkeypatch.setattr(os.path, name, self._denying(name, getattr(os.path, name)))
        # These look at the name itself, so only the folders on the way are followed.
        for name in ("lstat", "readlink"):
            monkeypatch.setattr(os, name, self._stopping(name, getattr(os, name), up_to=True))

        scandir = os.scandir

        def watched_scandir(path: str | Path = ".") -> _Entries:
            self.stop("scandir", path)
            return _Entries(scandir(path), self)

        monkeypatch.setattr(os, "scandir", watched_scandir)

    def _stopping(self, name, function, *, up_to: bool = False):  # type: ignore[no-untyped-def]
        def call(path, *args, **kwargs):  # type: ignore[no-untyped-def]
            if isinstance(path, (str, os.PathLike)):
                itself = up_to or kwargs.get("follow_symlinks") is False
                self.stop(name, path, up_to=itself)
            return function(path, *args, **kwargs)

        return call

    def _denying(self, name, function):  # type: ignore[no-untyped-def]
        def call(path):  # type: ignore[no-untyped-def]
            return False if self.leaves(name, path) else function(path)

        return call

    def stop(self, name: str, path: str | os.PathLike[str], *, up_to: bool = False) -> None:
        if self.leaves(name, path, up_to=up_to):
            raise FileNotFoundError(errno.ENOENT, "turned away by the test", os.fspath(path))

    def leaves(self, name: str, path: str | os.PathLike[str], *, up_to: bool = False) -> bool:
        if not self._reaches(os.fspath(path), up_to):
            return False
        self.touched.append(f"{name}({os.fspath(path)})")
        return True

    def _reaches(self, path: str, up_to: bool) -> bool:
        # What Windows makes of the path it is given; from here on names are literal, as
        # they already are in the long form.
        text = path if path.startswith("\\\\?\\") else os.path.abspath(path)
        if up_to:
            text = os.path.dirname(text)
        for _ in range(200):
            if self.marker in text.replace("\\", "/"):
                return True
            parts = Path(text).parts
            current = parts[0]
            for position, part in enumerate(parts[1:], start=2):
                current = os.path.join(current, part)
                try:
                    info = self._lstat(literal(current))
                except (OSError, ValueError):
                    return False
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION:
                    pointed_at = self._readlink(literal(current))
                    target = os.path.join(os.path.dirname(current), pointed_at)
                    text = os.path.normpath(os.path.join(target, *parts[position:]))
                    break
            else:
                return False
        return False


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_watch_sees_a_link_being_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for everything below: a watch that sees nothing proves nothing."""
    make_link(tmp_path / "direct", SHARE)
    make_link(tmp_path / "through", "direct")
    watch = Watch(monkeypatch, HOST)

    assert not (tmp_path / "direct").is_file()
    assert not (tmp_path / "through" / "x").exists()
    assert (tmp_path / "direct").is_symlink()
    assert len(watch.touched) == 2


# --------------------------------------------------------------------------------------
# Links that leave
# --------------------------------------------------------------------------------------


def _to_a_share(root: Path) -> str:
    make_link(root / "api" / "leaves.flow", f"{SHARE}/x.flow")
    return "api/leaves.flow"


def _to_a_share_in_the_long_form(root: Path) -> str:
    make_link(root / "api" / "leaves.flow", rf"\\?\UNC\{HOST}\share\x.flow")
    return "api/leaves.flow"


def _through_another_link(root: Path) -> str:
    make_link(root / "hop.flow", f"{SHARE}/x.flow")
    make_link(root / "api" / "leaves.flow", "../hop.flow")
    return "api/leaves.flow"


def _through_a_linked_folder(root: Path) -> str:
    make_link(root / "hop", SHARE)
    make_link(root / "api" / "leaves.flow", "../hop/x.flow")
    return "api/leaves.flow"


FORMS = [
    pytest.param(_to_a_share, id="share"),
    pytest.param(_to_a_share_in_the_long_form, id="long-form", marks=on_windows),
    pytest.param(_through_another_link, id="link-to-a-link"),
    pytest.param(_through_a_linked_folder, id="through-a-folder"),
]


@needs_git
@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("options", [(), ("--all-files",), ("--check",)])
def test_a_full_run_records_the_link_without_following_it(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch, form, options
) -> None:
    root = write_repo(
        tmp_path / "repo", {".omitnix.yaml": CONFIG_YAML, "api/orders_list.flow": ORDERS_FLOW}
    )
    rel = form(root)
    commit(root)
    watch = Watch(monkeypatch, HOST)

    code, _, err = cli("--root", str(root), *options)

    assert watch.touched == []
    if options == ("--check",):
        assert code == EXIT_STALE  # nothing was generated yet
        return
    assert code == EXIT_OK
    assert f"{rel}: {OUTSIDE}" in err
    index = json.loads((root / ".omitnix" / "index.json").read_text(encoding="utf-8"))
    entries = {entry["path"]: entry for entry in index["files"]}
    assert entries[rel]["status"] == "unknown"
    assert entries[rel]["reason"] == OUTSIDE
    assert entries["api/orders_list.flow"]["status"] == "analyzed"


@needs_git
@pytest.mark.parametrize("form", FORMS)
def test_naming_the_link_on_the_command_line_does_not_follow_it(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch, form
) -> None:
    root = write_repo(
        tmp_path / "repo", {".omitnix.yaml": CONFIG_YAML, "api/orders_list.flow": ORDERS_FLOW}
    )
    rel = form(root)
    commit(root)
    watch = Watch(monkeypatch, HOST)

    for given in (rel, str(root / rel)):
        code, _, err = cli("--root", str(root), "--files", given, "api/orders_list.flow")
        assert code == EXIT_OK
        assert f"no such file under {root}: {given}" in err

        code, out, err = cli("--root", str(root), "--print", given)
        assert code == EXIT_ERROR
        assert out == ""
        assert f"{given} is outside {root}" in err
    assert watch.touched == []


@needs_git
@pytest.mark.parametrize("form", FORMS)
def test_the_gate_does_not_follow_a_new_link(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch, form
) -> None:
    root = commit(
        write_repo(
            tmp_path / "repo",
            {".omitnix.yaml": CONFIG_YAML, "api/orders_list.flow": ORDERS_FLOW},
        )
    )
    rel = form(root)
    watch = Watch(monkeypatch, HOST)

    code, _, err = cli("--root", str(root), "--gate")
    assert watch.touched == []
    assert code == EXIT_OK
    assert f"no such file under {root}: {rel}" in err


@needs_git
def test_a_tracked_file_under_a_folder_that_became_a_link_is_recorded_not_followed(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_repo(tmp_path / "repo", {"api/a.flow": ORDERS_FLOW, "lib/deep/b.flow": "x"})
    commit(root)
    shutil.rmtree(root / "lib")
    make_link(root / "lib", SHARE)
    watch = Watch(monkeypatch, HOST)

    report = build_report(load_config(root))
    assert watch.touched == []
    record = report.file("lib/deep/b.flow")
    assert record is not None and record.reason == OUTSIDE
    assert report.file("api/a.flow").status is Status.ANALYZED


@pytest.mark.parametrize("target", ["../elsewhere", "{outside}"])
@pytest.mark.parametrize("tracked", [pytest.param(True, marks=needs_git), False])
def test_a_folder_outside_is_not_listed(
    tmp_path: Path,
    with_test_adapters: None,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    tracked: bool,
) -> None:
    """The link is on the record under its own name; what is behind it is nobody's content
    here. An exclusion written for everything under that folder still covers the link."""
    outside = tmp_path / "elsewhere"
    write_repo(outside, {"private.flow": ORDERS_FLOW})
    root = write_repo(
        tmp_path / "repo",
        {"api/a.flow": ORDERS_FLOW, ".omitnix.yaml": "exclude: ['notes/**']\n"},
    )
    make_link(root / "shared", target.format(outside=outside))
    make_link(root / "notes", target.format(outside=outside))
    if tracked:
        commit(root)
    watch = Watch(monkeypatch, "/elsewhere")

    report = build_report(load_config(root), tracked_only=tracked)
    assert watch.touched == []
    assert [record.path for record in report.files if "." not in record.path] == ["shared"]
    record = report.file("shared")
    assert record is not None and record.status is Status.UNCLAIMED
    assert record.reason == f"{OUTSIDE}; no adapter claims '(no extension)'"


def test_a_link_leaving_by_way_of_a_name_that_is_not_there_is_not_followed(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a link opens nothing, and resolving it still walks on to where it points."""
    write_repo(tmp_path / "elsewhere", {"x.flow": ORDERS_FLOW})
    root = write_repo(tmp_path / "repo", {"api/a.flow": ORDERS_FLOW})
    make_link(root / "api" / "leaves.flow", "gone/../../../elsewhere/x.flow")
    config = load_config(root)
    assert config.links().leads_outside("api/leaves.flow")
    watch = Watch(monkeypatch, "/elsewhere")

    record = build_report(config, tracked_only=False).file("api/leaves.flow")
    assert record is not None and record.reason == OUTSIDE
    assert cli("--root", str(root), "--files", "api/leaves.flow")[0] == EXIT_OK
    assert cli("--root", str(root), "--print", "api/leaves.flow")[0] == EXIT_ERROR
    assert watch.touched == []


@on_windows
@pytest.mark.parametrize("hop", ["hop.", "hop ", "nul", "/".join(["d" * 60] * 5) + "/hop"])
def test_a_link_by_way_of_a_name_windows_programs_cannot_write_is_not_followed(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch, hop: str
) -> None:
    """Windows takes the text of a link as it is written, at any length. In a path given to
    a call it drops the dot or space at the end of a name, and stops at 260 characters. So
    asking about ``hop.`` by its path answers for another name than the link leads to."""
    root = _inside_repo(tmp_path)
    away = literal(root / hop)
    os.makedirs(os.path.dirname(away), exist_ok=True)
    os.symlink(SHARE.replace("/", os.sep), away, target_is_directory=True)
    make_link(root / "api" / "leaves.flow", f"../{hop}/x.flow")
    make_link(root / ".git", f"{hop}/repo.git")
    config = load_config(root)
    adapters = build_adapter_set(config.adapters)
    watch = Watch(monkeypatch, HOST)
    assert not (root / "api" / "leaves.flow").is_file()
    assert len(watch.touched) == 1  # the control: the system does get there
    watch.touched.clear()

    def no_git(command, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError(f"started {command}")

    monkeypatch.setattr(subprocess, "run", no_git)
    for rel in ("api/leaves.flow", f"{hop}/x.flow", f"{hop}./x.flow"):
        assert analyze_file(rel, adapters, config).status is Status.UNKNOWN
        assert cli("--root", str(root), "--print", rel)[0] == EXIT_ERROR
    assert build_report(config).file("api/leaves.flow").reason == OUTSIDE
    assert watch.touched == []


@on_windows
def test_a_link_to_a_long_path_inside_the_repository_is_still_read(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = _inside_repo(tmp_path)
    folder = "/".join(["d" * 60] * 5)
    os.makedirs(literal(root / folder))
    shutil.copy(root / "tools" / "x.flow", literal(root / folder / "x.flow"))
    make_link(root / "api" / "alias.flow", f"../{folder}/x.flow", directory=False)

    config = load_config(root)
    assert (root / "api" / "alias.flow").is_file()
    assert not config.links().leads_outside("api/alias.flow")


@on_windows
def test_a_junction_leaving_the_repository_is_not_entered(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "elsewhere"
    write_repo(outside, {"private.flow": ORDERS_FLOW})
    root = write_repo(
        tmp_path / "repo",
        {"api/a.flow": ORDERS_FLOW, ".omitnix.yaml": "exclude: ['notes/**']\n"},
    )
    make_junction(root / "shared", outside)
    make_junction(root / "notes", outside)
    watch = Watch(monkeypatch, "/elsewhere")

    report = build_report(load_config(root), tracked_only=False)
    assert watch.touched == []
    assert "shared/private.flow" not in {record.path for record in report.files}
    assert report.file("notes") is None
    record = report.file("shared")
    assert record is not None and (record.reason or "").startswith(OUTSIDE)


@needs_git
def test_a_php_file_requiring_the_link_does_not_follow_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("tree_sitter_php")
    pytest.importorskip("sqlglot")
    root = write_repo(
        tmp_path / "repo",
        {
            "api/list.php": "<?php\nrequire __DIR__ . '/../lib/db.php';\n"
            "require __DIR__ . '/../hop/more.php';\n",
        },
    )
    make_link(root / "lib" / "db.php", f"{SHARE}/db.php")
    make_link(root / "hop", SHARE)
    commit(root)
    config = load_config(root)
    build_adapter_set(config.adapters)
    watch = Watch(monkeypatch, HOST)

    report = build_report(config)
    assert watch.touched == []
    record = report.file("api/list.php")
    assert record is not None
    details = [item.detail for item in record.unresolved]
    assert len(details) == 2
    assert all(text.startswith("the required file is outside the repository") for text in details)


@on_windows
@needs_git
def test_a_php_file_cannot_reach_the_link_by_spelling_it_another_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows drops a dot or a space at the end of a name in a path it is given."""
    pytest.importorskip("tree_sitter_php")
    pytest.importorskip("sqlglot")
    spellings = ("HOP", "hop.", "hop ", "hop..", "hop. ", "hop./y/..", "hop::$INDEX_ALLOCATION")
    spellings += ("lib./hop", "lib /hop.", ".../hop")
    lines = [f"require __DIR__ . '/../{name}/db.php';\n" for name in spellings]
    root = write_repo(tmp_path / "repo", {"api/list.php": "<?php\n" + "".join(lines)})
    make_link(root / "hop", SHARE)
    make_link(root / "lib" / "hop", SHARE)
    commit(root)
    config = load_config(root)
    build_adapter_set(config.adapters)
    watch = Watch(monkeypatch, HOST)

    record = build_report(config).file("api/list.php")
    assert watch.touched == []
    assert record is not None
    details = [item.detail for item in record.unresolved]
    assert len(details) == len(spellings)
    assert all(text.startswith("the required file is outside the repository") for text in details)


def test_a_workspace_run_does_not_follow_the_links_of_its_repositories(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    alpha = write_repo(workspace / "alpha", {"api/a.flow": ORDERS_FLOW})
    (alpha / ".git").mkdir()
    _to_a_share(alpha)
    make_link(alpha / "CLAUDE.md", f"{SHARE}/CLAUDE.md")
    make_link(workspace / "group", SHARE)
    watch = Watch(monkeypatch, HOST)

    result = run_workspace(workspace, out_dir=None, write_documents=False)
    assert watch.touched == []
    (run,) = result.runs
    assert run.ok and run.report is not None
    assert run.report.file("api/leaves.flow").reason == OUTSIDE
    assert main(["--workspace", str(workspace), "--status"], io.StringIO(), io.StringIO()) == 0
    assert watch.touched == []


@pytest.mark.parametrize("by_way_of_another", [False, True])
def test_a_workspace_run_does_not_ask_what_a_git_link_leads_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_way_of_another: bool
) -> None:
    """The folder says it is a repository. git itself is not started on the share either."""
    workspace = tmp_path / "workspace"
    write_repo(workspace / "alpha", {"a.css": "/* Shared colours */\n"})
    make_link(
        workspace / "alpha" / ".git",
        "../../gits/alpha.git" if by_way_of_another else f"{SHARE}/alpha.git",
    )
    make_link(tmp_path / "gits" / "alpha.git", f"{SHARE}/alpha.git")
    watch = Watch(monkeypatch, HOST)

    def no_git(command, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError(f"started {command}")

    monkeypatch.setattr(subprocess, "run", no_git)
    result = run_workspace(workspace, out_dir=None, write_documents=False)

    assert watch.touched == []
    (run,) = result.runs
    assert run.ok and run.report is not None
    assert run.discovery_mode == "walked"
    assert "git could not list tracked files" in run.discovery_note
    assert run.report.file("a.css").status is Status.ANALYZED


@pytest.mark.parametrize("linked", [".omitnix-workspace", ".omitnix-workspace/repos"])
def test_a_workspace_run_does_not_write_through_a_link_it_was_not_asked_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    """Started inside the workspace, the documents go to a folder the workspace holds."""
    workspace = tmp_path / "workspace"
    write_repo(workspace / "alpha", {"a.css": "/* Shared colours */\n"})
    (workspace / "alpha" / ".git").mkdir()
    make_link(workspace / linked, SHARE)
    monkeypatch.chdir(workspace)
    watch = Watch(monkeypatch, HOST)

    code, _, err = cli("--workspace", ".", "--jobs", "1")
    assert watch.touched == []
    assert code == EXIT_ERROR
    assert "outside" in err


@needs_git
def test_a_git_directory_kept_elsewhere_on_this_machine_still_works(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    root = commit(write_repo(workspace / "alpha", {"a.css": "/* Shared colours */\n"}))
    (tmp_path / "gits").mkdir()
    shutil.move(root / ".git", tmp_path / "gits" / "alpha.git")
    make_link(root / ".git", "../../gits/alpha.git")
    write_repo(root, {"untracked.css": "/* not listed */\n"})

    report = build_report(load_config(root))
    assert report.generated.commit is not None
    assert [record.path for record in report.files] == ["a.css"]
    (run,) = run_workspace(workspace, out_dir=None, write_documents=False).runs
    assert run.discovery_mode == "tracked"


@on_windows
def test_a_junction_out_of_the_workspace_is_named_not_entered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_repo(tmp_path / "elsewhere" / "beta", {"b.css": "/* b */\n"})
    (tmp_path / "elsewhere" / "beta" / ".git").mkdir()
    workspace = tmp_path / "workspace"
    (workspace / "alpha" / ".git").mkdir(parents=True)
    make_junction(workspace / "group", tmp_path / "elsewhere")
    make_junction(workspace / "again", workspace / "alpha")
    watch = Watch(monkeypatch, "/elsewhere")

    found = discover_repositories(workspace)
    assert watch.touched == []
    assert found.repositories == ("again", "alpha")
    assert found.unreadable_directories == ("group: leads outside the workspace; not followed",)


# --------------------------------------------------------------------------------------
# The files the tool reads and writes for itself
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [".omitnix.yaml", ".omitnix.yml"])
def test_a_configuration_file_leading_outside_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Refused rather than ignored: running without it would drop its exclusions."""
    root = write_repo(tmp_path / "repo", {"a.css": "/* a */\n"})
    make_link(root / name, f"{SHARE}/omitnix.yaml")
    watch = Watch(monkeypatch, HOST)

    with pytest.raises(ConfigError, match="leads outside the repository.*--config"):
        load_config(root)
    assert watch.touched == []


def test_a_configuration_file_named_by_the_user_may_be_anywhere(tmp_path: Path) -> None:
    root = write_repo(tmp_path / "repo", {"a.css": "/* a */\n"})
    shared = write_repo(tmp_path / "shared", {"omitnix.yaml": "exclude: ['old/**']\n"})
    make_link(root / ".omitnix.yaml", shared / "omitnix.yaml", directory=False)

    assert "old/**" in load_config(root, root / ".omitnix.yaml").exclude


@pytest.mark.parametrize("linked", [".omitnix", ".omitnix/index.json"])
def test_an_index_leading_outside_is_neither_read_nor_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    root = write_repo(tmp_path / "repo", {"a.css": "/* a */\n"})
    make_link(root / linked, f"{SHARE}/{linked}")
    config = load_config(root)
    watch = Watch(monkeypatch, HOST)

    code, _, err = cli("--root", str(root), "--check")
    assert code == EXIT_STALE
    assert "leads outside the repository, so it was not read" in err

    code, _, err = cli("--root", str(root))
    assert code == EXIT_ERROR
    assert ("outside" if linked == ".omitnix" else "refusing to write through a link") in err

    status = survey_repository("repo", root)
    assert status.state == "unreadable"
    assert "leads outside the repository" in status.detail
    with pytest.raises(OmitnixError):
        write_document(config.json_path, "{}\n", root=config.root)
    assert watch.touched == []


# --------------------------------------------------------------------------------------
# What stays as it was
# --------------------------------------------------------------------------------------


def _inside_repo(tmp_path: Path) -> Path:
    return write_repo(
        tmp_path / "repo", {"api/orders_list.flow": ORDERS_FLOW, "tools/x.flow": ORDERS_FLOW}
    )


@pytest.mark.parametrize(
    "target",
    [
        "orders_list.flow",
        "../api/orders_list.flow",
        "../../repo/api/orders_list.flow",
        "{root}/api/orders_list.flow",
        "{root}/tools/../api/orders_list.flow",
        pytest.param(r"\\?\{root}\api\orders_list.flow", marks=on_windows),
        pytest.param("{upper}/API/Orders_List.flow", marks=on_windows),
        pytest.param("{rooted}/api/orders_list.flow", marks=on_windows),
        pytest.param("../nowhere/../api/orders_list.flow", marks=on_windows),
    ],
)
@pytest.mark.parametrize("tracked", [pytest.param(True, marks=needs_git), False])
def test_a_link_that_stays_inside_is_read_however_it_is_written(
    tmp_path: Path, with_test_adapters: None, target: str, tracked: bool
) -> None:
    root = _inside_repo(tmp_path)
    text = target.format(
        root=root, upper=str(root).upper(), rooted=str(root)[len(root.drive) :]
    )
    make_link(root / "api" / "alias.flow", text, directory=False)
    if tracked:
        commit(root)

    config = load_config(root)
    report = build_report(config, tracked_only=tracked)
    alias, original = report.file("api/alias.flow"), report.file("api/orders_list.flow")
    assert alias is not None and original is not None
    assert alias.status is original.status is Status.ANALYZED
    assert alias.fields == original.fields
    # Select the same name and adapter as a full scan, including for an alias.
    partial = build_report(config, files=["api/alias.flow"], tracked_only=tracked)
    assert [record.path for record in partial.files] == ["api/alias.flow"]
    assert partial.files[0].status is Status.ANALYZED
    assert partial.files[0].fields == original.fields


def test_a_link_written_with_the_name_the_root_was_given_by_is_read(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/srv/app`` may itself be a link, and an absolute link in the repository says
    ``/srv/app/...``. The person running this chose that name, so it is the repository."""
    root = _inside_repo(tmp_path)
    given = tmp_path / "given"
    make_link(given, root)
    make_link(root / "api" / "alias.flow", given / "api" / "orders_list.flow", directory=False)

    report = build_report(load_config(given), tracked_only=False)
    assert report.file("api/alias.flow").status is Status.ANALYZED

    partial = build_report(load_config(root), files=[str(given / "tools" / "x.flow")])
    assert [record.path for record in partial.files] == ["tools/x.flow"]

    # Started inside it, only the shell still knows that name.
    monkeypatch.chdir(root)
    monkeypatch.setenv("PWD", str(given))
    report = build_report(load_config(Path.cwd()), tracked_only=False)
    assert report.file("api/alias.flow").status is Status.ANALYZED


def test_a_name_that_only_looks_like_the_root_is_not_taken_for_it(tmp_path: Path) -> None:
    """``given/../repo`` need not be ``repo`` next to ``given`` when ``given`` is a link."""
    root = _inside_repo(tmp_path / "real")
    write_repo(tmp_path / "repo", {"api/other.flow": ORDERS_FLOW})
    (tmp_path / "real" / "sub").mkdir()
    make_link(tmp_path / "given", tmp_path / "real" / "sub")

    config = load_config(tmp_path / "given" / ".." / "repo")
    other = tmp_path / "repo"
    if config.root != other:  # Windows folds the ``..`` away before it looks at the disk
        assert config.root == root
        assert other not in config.known_as


@on_windows
@pytest.mark.parametrize(
    ("target", "leaves"),
    [
        (rf"\\?\UNC\{HOST}\share\repo\api\a.flow", False),
        (rf"\\{HOST}\SHARE\repo\api\a.flow", False),
        ("Z:\\repo\\api\\a.flow", False),
        (rf"\\?\UNC\{HOST}\share\other\a.flow", True),
        (rf"\\?\UNC\{HOST}\share\repo\..\other\a.flow", True),
        (r"\\?\UNC\other.example.invalid\share\repo\api\a.flow", True),
        (r"\\?\Volume{00000000-0000-0000-0000-000000000000}\repo\api\a.flow", True),
    ],
)
def test_a_root_on_a_share_keeps_the_links_inside_it(
    monkeypatch: pytest.MonkeyPatch, target: str, leaves: bool
) -> None:
    """The scanning person chose the share. ``Z:`` is what they call it."""

    class Info:
        def __init__(self, link: bool) -> None:
            self.st_mode = stat.S_IFLNK if link else stat.S_IFREG

    monkeypatch.setattr(os, "lstat", lambda path: Info(str(path).endswith("alias.flow")))
    monkeypatch.setattr(os, "readlink", lambda path: target)
    links = LinkCheck(Path(rf"\\{HOST}\share\repo"), (Path("Z:\\repo"),))

    assert links.leads_outside("api/alias.flow") is leaves
    assert links.leads_outside("api/a.flow") is False


@needs_git
def test_a_linked_folder_inside_the_repository_is_treated_as_before(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = _inside_repo(tmp_path)
    make_link(root / "again", "api")
    commit(root)
    config = load_config(root)

    for tracked in (True, False):
        paths = [record.path for record in build_report(config, tracked_only=tracked).files]
        assert [path for path in paths if path.endswith(".flow") or path == "again"] == [
            "api/orders_list.flow",
            "tools/x.flow",
        ]


@needs_git
def test_links_that_go_round_in_a_circle_do_not_count_as_leading_outside(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = _inside_repo(tmp_path)
    make_link(root / "api" / "one.flow", "two.flow", directory=False)
    make_link(root / "api" / "two.flow", "one.flow", directory=False)
    commit(root)
    config = load_config(root)

    # A loop is an unreadable entry, not an absent file or an outside link.
    for tracked in (True, False):
        report = build_report(config, tracked_only=tracked)
        for name in ("api/one.flow", "api/two.flow"):
            record = report.file(name)
            assert record is not None and record.status is Status.UNKNOWN
            assert record.reason and "outside" not in record.reason


def test_a_link_leaving_by_way_of_a_circle_is_not_followed(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _inside_repo(tmp_path)
    make_link(root / "circle", "circle")
    make_link(root / "hop", SHARE)
    make_link(root / "api" / "leaves.flow", "../circle/../hop/x.flow")
    config = load_config(root)
    assert config.links().leads_outside("api/leaves.flow")
    watch = Watch(monkeypatch, HOST)

    record = build_report(config, tracked_only=False).file("api/leaves.flow")
    assert record is not None and record.reason == OUTSIDE
    assert watch.touched == []


def test_a_long_way_round_to_a_share_is_still_seen(
    tmp_path: Path, with_test_adapters: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More links than any system follows. The end of it cannot be vouched for."""
    root = _inside_repo(tmp_path)
    make_link(root / "api" / "n0.flow", f"{SHARE}/x.flow")
    for number in range(1, 100):
        make_link(root / "api" / f"n{number}.flow", f"n{number - 1}.flow")
    config = load_config(root)
    adapters = build_adapter_set(config.adapters)
    watch = Watch(monkeypatch, HOST)

    record = analyze_file("api/n99.flow", adapters, config)
    assert record.reason == OUTSIDE
    assert watch.touched == []


@needs_git
def test_the_unknown_link_still_decides_the_exit_code_when_asked_to(
    tmp_path: Path, with_test_adapters: None
) -> None:
    root = write_repo(
        tmp_path / "repo",
        {".omitnix.yaml": "fail_on_unknown: true\n", "api/a.flow": ORDERS_FLOW},
    )
    _to_a_share(root)
    commit(root)
    assert cli("--root", str(root))[0] == EXIT_UNKNOWN
    assert cli("--root", str(root), "--check")[0] == EXIT_UNKNOWN
