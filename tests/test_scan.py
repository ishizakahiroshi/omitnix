"""A path must keep its identity and its read errors through discovery and rechecking."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omitnix.analyze import build_report
from omitnix.cli import EXIT_ERROR, EXIT_GATE, EXIT_OK, EXIT_STALE, EXIT_UNKNOWN
from omitnix.config import load_config
from omitnix.scan import discover_files, select_files
from omitnix.workspace import repository_config, survey_repository

from .conftest import write_repo
from .test_cli import run


@pytest.mark.parametrize("output", ["docs/out/", "docs/[ab]", "."])
def test_index_excludes_itself_and_keeps_the_source(tmp_path: Path, output: str) -> None:
    write_repo(tmp_path, {".omitnix.yaml": f"output_dir: '{output}'\nfail_on_unknown: true\n"})
    (tmp_path / "docs/a").mkdir(parents=True)
    (tmp_path / "docs/a/broken.SH").write_bytes(b"\xff")
    args = ["--root", str(tmp_path), "--all-files"]

    assert run(args)[0] == EXIT_UNKNOWN
    assert run([*args, "--check"])[0] == EXIT_UNKNOWN
    config = load_config(tmp_path)
    assert select_files(config, [str(config.json_path)]).skipped == 1


def test_workspace_output_is_a_literal_directory(tmp_path: Path) -> None:
    write_repo(tmp_path, {"a/keep.css": "", "[ab]/workspace.json": "{}"})
    config = repository_config(tmp_path, apply_workspace_excludes=False, out_dir=tmp_path / "[ab]")
    assert discover_files(config, tracked_only=False) == ["a/keep.css"]


def test_exclusions_agree_across_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["skip/a.css", "src/a.css", "src/sub/b.css"]
    write_repo(tmp_path, {name: "" for name in names})
    write_repo(tmp_path, {".omitnix.yaml": "exclude: ['skip/', 'src/*', '.omitnix.yaml']\n"})
    monkeypatch.setattr("omitnix.scan.tracked_files", lambda root: names)
    config = load_config(tmp_path)
    selected = select_files(config, names)
    assert discover_files(config) == discover_files(config, tracked_only=False) == ["src/sub/b.css"]
    assert selected == ["src/sub/b.css"] and selected.skipped == 2


def test_incomplete_walk_keeps_the_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_repo(tmp_path, {"src/a.css": ""})
    args = ["--root", str(tmp_path), "--all-files"]
    assert run(args)[0] == EXIT_OK
    index = load_config(tmp_path).json_path
    before = index.read_bytes()
    scandir = os.scandir

    def list_directory(path):
        if path == str(tmp_path / "src"):
            raise PermissionError(13, "Permission denied", path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", list_directory)
    code, _, err = run(args)
    assert code == EXIT_ERROR and "src" in err
    assert run([*args, "--check"])[0] == EXIT_ERROR
    assert index.read_bytes() == before


@pytest.mark.parametrize("denied", ["a.css", ".omitnix/index.json", ".omitnix.yaml", "."])
def test_denied_stat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: str) -> None:
    root = tmp_path / "sample"
    write_repo(root, {"a.css": "", ".omitnix.yaml": "fail_on_unknown: true\n"})
    monkeypatch.setattr("omitnix.scan.tracked_files", lambda root: ("a.css", "absent.css"))
    args = ["--root", str(root)]
    assert run(args)[0] == EXIT_OK

    def guard(method):
        def checked(path, *args, **kwargs):
            if path == root / denied:
                raise PermissionError(13, "Permission denied")
            return method(path, *args, **kwargs)

        return checked

    monkeypatch.setattr(Path, "stat", guard(Path.stat))
    monkeypatch.setattr(Path, "open", guard(Path.open))
    if denied == "a.css":
        for flags in ([], ["--files", denied], ["--print", denied], ["--check"]):
            code, out, err = run([*args, *flags])
            assert code == EXIT_UNKNOWN and "Permission denied" in out + err
    elif denied == ".omitnix/index.json":
        code, _, err = run([*args, "--check"])
        assert code == EXIT_STALE and "could not be read" in err
        assert survey_repository("sample", root).state == "unreadable"
    else:
        assert run([*args, "--check"])[0] == EXIT_ERROR
        assert run([*args, "--config", str(root / ".omitnix.yaml")])[0] == EXIT_ERROR


@pytest.mark.parametrize("flag", ["--files", "--print"])
def test_request_in_unreadable_folder_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    write_repo(tmp_path, {"src/a.css": ""})
    resolve = Path.resolve

    def denied(path, *args, **kwargs):
        if path == tmp_path / "src":
            raise PermissionError(13, "Permission denied", str(path))
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", denied)
    code, _, err = run(["--root", str(tmp_path), flag, "src/a.css"])
    assert code == EXIT_ERROR
    assert "could not resolve requested file" in err


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires named pipes")
def test_non_regular_source_is_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.mkfifo(tmp_path / "pipe.sh")
    monkeypatch.setattr("omitnix.scan.tracked_files", lambda root: ("pipe.sh",))
    config = load_config(tmp_path)
    assert discover_files(config) == select_files(config, ["pipe.sh"]) == ["pipe.sh"]


def test_link_keeps_name_and_exclusions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_repo(tmp_path, {".omitnix.yaml": "fail_on_unknown: true\n"})
    (tmp_path / "body.dat").write_bytes(b"\xff")
    (tmp_path / "vendor").mkdir()
    try:
        (tmp_path / "alias.SH").symlink_to("body.dat")
        (tmp_path / "vendor/copy.sh").symlink_to("../body.dat")
        (tmp_path / "lost.css").symlink_to("absent.dat")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")

    names = ("alias.SH", "body.dat", "vendor/copy.sh", "lost.css")
    monkeypatch.setattr("omitnix.scan.tracked_files", lambda root: names)
    monkeypatch.setattr("omitnix.gate.newly_added_files", lambda root: frozenset({"alias.SH"}))
    config = load_config(tmp_path)
    full = build_report(config)
    partial = build_report(config, files=list(names))
    assert [r.path for r in full.unknown_files] == ["alias.SH", "lost.css"]
    assert partial.files == full.files
    assert partial.coverage.skipped_by_config == 1
    args = ["--root", str(tmp_path)]
    assert run([*args, "--files", "alias.SH"])[0] == EXIT_UNKNOWN
    assert run([*args, "--gate"])[0] == EXIT_GATE
    monkeypatch.setattr("omitnix.scan.tracked_files", lambda root: ("alias.SH",))
    code, out, _ = run([*args, "--all-files", "--print", "alias.SH"])
    assert code == EXIT_UNKNOWN and json.loads(out) == full.file("alias.SH").to_json()


def test_unclaimed_script_had_no_analysis_to_lose(tmp_path: Path) -> None:
    write_repo(tmp_path, {"tool": "plain text\n"})
    assert run(["--root", str(tmp_path), "--all-files"])[0] == EXIT_OK
    (tmp_path / "tool").write_bytes(b"#!sh\n\xff")
    assert survey_repository("sample", tmp_path, tracked_only=False).state == "stale"
