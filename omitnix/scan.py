"""Finding the files to analyze.

Discovery is deliberately blunt: everything under the root that the include patterns
accept and the exclude patterns do not. There is no "interesting file types" filter,
because a file type nobody thought about is precisely the case this tool must not
silently drop -- it becomes an ``unknown`` record later instead.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from glob import escape
from pathlib import Path

from .config import Config, is_file_candidate
from .errors import OmitnixError
from .gitmeta import tracked_files
from .globs import directory_is_pruned, glob_match, is_excluded, matches_any, normalize
from .links import LinkCheck, _literal, entry_is_link

__all__ = [
    "effective_exclude",
    "discover_files",
    "discover_with_stats",
    "discover_repository_files",
    "Discovery",
    "RepoDiscovery",
    "requested_file",
    "select_files",
    "SelectionResult",
]


def effective_exclude(config: Config) -> tuple[str, ...]:
    """Configured exclusions plus the tool's own output directory."""
    output = Path(normalize(config.output_dir)).as_posix()
    own_output = "index.json" if output == "." else f"{escape(output)}/**"
    if own_output in config.exclude:
        return config.exclude
    return config.exclude + (own_output,)


def _is_included(config: Config, exclude: tuple[str, ...], rel: str) -> bool:
    return matches_any(config.include, rel) and not is_excluded(exclude, rel)


def _walk(root: Path, links: LinkCheck) -> Iterator[tuple[str, list[str], list[str], list[str]]]:
    """``os.walk`` from the top down, with the links that lead outside set apart.

    ``os.walk`` asks of every entry whether it is a directory, and for a link that question
    goes to wherever the link points. Here a link that leads outside is not asked.
    """
    stack = [str(root)]
    while stack:
        folder = stack.pop()
        dirs: list[str] = []
        files: list[str] = []
        outside: list[str] = []
        try:
            # Keep the logical name for reporting and link checks. The OS must
            # also be able to list directories past the Windows path limit.
            long_path = (
                os.name == "nt"
                and len(folder.encode("utf-16-le", "surrogatepass")) >= 248 * 2
            )
            with os.scandir(_literal(folder) if long_path else folder) as entries:
                for entry in entries:
                    if entry_is_link(entry) and links.path_leads_outside(
                        Path(folder) / entry.name
                    ):
                        outside.append(entry.name)
                        continue
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        is_dir = False
                    (dirs if is_dir else files).append(entry.name)
        except OSError as exc:
            # An incomplete walk must not replace the index with a smaller one.
            raise OmitnixError(
                f"could not list {folder}: {exc.strerror or exc}"
            ) from exc
        yield folder, dirs, files, outside
        for name in reversed(dirs):
            path = os.path.join(folder, name)
            if not os.path.islink(_literal(path)):
                stack.append(path)


@dataclass(frozen=True, slots=True)
class Discovery:
    """What one walk of a repository found, and what it decided not to look at.

    The two rejection counts exist so that a caller can say out loud how much of a tree
    an exclusion list removed. A workspace run leans on broad defaults, and an exclusion
    nobody can see the size of is how a survey quietly stops covering anything.

    ``pruned_directories`` counts directory *trees* skipped whole, not the files inside
    them: the walk never enters them, so their contents were never counted. Saying
    "3 trees pruned" is the honest form of that; a file count would be invented.
    """

    files: list[str]
    #: Files the walk saw and the include/exclude patterns rejected.
    excluded_files: int = 0
    #: Directory trees the walk skipped whole. Their contents are in no count here.
    pruned_directories: int = 0


def discover_with_stats(config: Config) -> Discovery:
    """One walk of the repository, reporting what it kept and what it turned away."""
    exclude = effective_exclude(config)
    root = config.root
    found: list[str] = []
    excluded_files = 0
    pruned_directories = 0

    for dirpath, dirnames, filenames, outside in _walk(root, config.links()):
        rel_dir = normalize(str(Path(dirpath).relative_to(root)))
        rel_dir = "" if rel_dir == "." else rel_dir
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = f"{rel_dir}/{name}" if rel_dir else name
            if directory_is_pruned(exclude, child):
                pruned_directories += 1
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for filename in filenames:
            rel = f"{rel_dir}/{filename}" if rel_dir else filename
            if _is_included(config, exclude, rel):
                found.append(rel)
            else:
                excluded_files += 1
        for name in outside:
            # Whether it stands for a file or a folder cannot be asked, so an exclusion of
            # everything under a folder (``shared/**``) covers the link ``shared`` too.
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if not _is_included(config, exclude, rel):
                excluded_files += 1
            elif directory_is_pruned(exclude, rel):
                pruned_directories += 1
            else:
                found.append(rel)

    return Discovery(
        files=sorted(found),
        excluded_files=excluded_files,
        pruned_directories=pruned_directories,
    )


@dataclass(frozen=True, slots=True)
class RepoDiscovery:
    """The files one repository offers a run, and how they were found."""

    files: list[str]
    #: ``tracked`` or ``walked``. Reported to the caller: the two answer different
    #: questions, and a document that mixed them without saying so would be comparing a
    #: repository's committed content against another run's working directory.
    mode: str
    excluded_files: int = 0
    pruned_directories: int = 0
    #: Tracked by git but not present on disk (deleted, or a submodule gitlink). Counted
    #: rather than dropped: they are files the index says exist.
    tracked_but_absent: int = 0
    note: str = ""


def discover_repository_files(config: Config, *, tracked_only: bool = True) -> RepoDiscovery:
    """What to analyze in one repository -- a single run, or one repository of a workspace.

    The default is what git tracks. A working tree also holds local scratch that is
    ignored on purpose -- one repository measured here keeps 24,436 files under a `tmp/`
    directory of database data directories and browser profiles -- and none of it is the
    repository's content. Committed files are, and they are the same set on every machine.

    That last clause is why a single-repository run uses this too, and not only a
    workspace one: a single run used to walk the filesystem unconditionally instead, which
    meant it was answering a different question depending on whose machine it ran on. On
    one real repository, wiring `--check` into CI surfaced this directly: the committed
    `.omitnix/index.json` had been generated on a developer's machine holding 66 files git
    does not track (a generated file, two other tools' scratch directories, stray
    `_scratch_*` files), so a clean CI checkout of the very same commit discovered 738
    files where the index said 803, and `--check` failed for a reason that had nothing to
    do with the inventory being stale -- the index was never reproducible from the
    repository at all. `--all-files` (``tracked_only=False``) asks for the walk on
    purpose, and still gets it, unlike that accident.

    The cost of the tracked-only default is that a brand new file, not yet added, is
    invisible here. That is the right trade for an index meant to be reproduced from a
    clean checkout, and the wrong one for the new-file gate, which is why the gate does
    not use this and looks at the working tree instead (:func:`omitnix.gitmeta.newly_added_files`).

    When git cannot answer, this walks the tree instead and says so in ``note``. Reporting
    zero files because the question could not be asked would be a repository silently
    emptied.
    """
    exclude = effective_exclude(config)
    if tracked_only:
        listed = tracked_files(config.root)
        if listed is not None:
            links = config.links()
            kept: list[str] = []
            excluded = 0
            absent = 0
            for raw in listed:
                rel = normalize(raw)
                if not _is_included(config, exclude, rel):
                    excluded += 1
                    continue
                if links.leads_outside(rel):
                    # On the record with the reason it is not read (omitnix.analyze),
                    # whatever is or is not at the other end of it on this machine. The
                    # same exclusions cover it as in a walk.
                    if directory_is_pruned(exclude, rel):
                        excluded += 1
                    else:
                        kept.append(rel)
                    continue
                if not is_file_candidate(config.root / rel, source=True):
                    absent += 1
                    continue
                kept.append(rel)
            return RepoDiscovery(
                files=sorted(kept),
                mode="tracked",
                excluded_files=excluded,
                tracked_but_absent=absent,
            )
        note = "git could not list tracked files, so the working tree was walked instead"
    else:
        note = ""

    walked = discover_with_stats(config)
    return RepoDiscovery(
        files=walked.files,
        mode="walked",
        excluded_files=walked.excluded_files,
        pruned_directories=walked.pruned_directories,
        note=note,
    )


def discover_files(config: Config, *, tracked_only: bool = True) -> list[str]:
    """Repository-relative POSIX paths, sorted, for a full run.

    Delegates to :func:`discover_repository_files` and keeps only the file list -- mode,
    counts and the fallback note matter to the caller (the CLI prints the note; a
    workspace run reports mode and counts per repository), not to this entry point. The
    two are one function, not two independent walks, so a single-repository run and one
    repository of a workspace can never disagree about which files exist for the same
    ``tracked_only``.
    """
    return discover_repository_files(config, tracked_only=tracked_only).files


class SelectionResult(list[str]):
    """Paths to analyze, carrying the count of paths dropped by the configuration."""

    def __init__(self, paths: list[str], skipped: int = 0, missing: tuple[str, ...] = ()):
        super().__init__(paths)
        self.skipped = skipped
        self.missing = missing


def requested_file(root: Path, raw: str) -> str | None:
    """Resolve the parent, preserving the name that discovery and adapter routing see."""
    path = root / raw
    try:
        # Keep the original containment check even though the record uses the alias.
        path.resolve().relative_to(root)
        relative = (path.parent.resolve() / path.name).relative_to(root)
    except (OSError, RuntimeError) as exc:
        raise OmitnixError(f"could not resolve requested file {raw}: {exc}") from exc
    return normalize(str(relative)) if is_file_candidate(path, source=True) else None


def select_files(config: Config, requested: list[str]) -> SelectionResult:
    """Filter an explicit file list (from a hook) through the same rules as a full run.

    A requested path that the configuration excludes is reported as skipped rather than
    dropped quietly, and a path outside the repository is an error the caller surfaces.
    """
    exclude = effective_exclude(config)
    links = config.links()
    kept: list[str] = []
    missing: list[str] = []
    skipped = 0

    for raw in requested:
        candidate = Path(raw)
        absolute = candidate if candidate.is_absolute() else config.root / candidate
        if links.path_leads_outside(absolute):
            missing.append(raw)
            continue
        try:
            rel = requested_file(config.root, raw)
        except ValueError:
            rel = None
        if rel is None:
            missing.append(raw)
            continue
        if _is_included(config, exclude, rel):
            kept.append(rel)
        else:
            skipped += 1

    return SelectionResult(sorted(set(kept)), skipped=skipped, missing=tuple(missing))


def matches_include(config: Config, rel: str) -> bool:
    return any(glob_match(pattern, rel) for pattern in config.include)
