"""Where a path of the scanned repository leads, found out without following it.

Following a link is what makes the connection. On Windows, asking whether a link to
``//host/share/x`` is a file already contacts that host and offers it the scanning user's
credentials, so a check made on where the path ended up comes too late. The repository
decides what its links point at; the person scanning it decides nothing but the root.

So every link on the way is read as text first, and a path that leads out of the root is
not handed to anything that follows links: not ``stat``, not ``resolve``, not a directory
listing, not ``open``. Whatever stays inside is followed exactly as before. The root is the
scanning person's own choice and may itself be reached through a link or lie on a share.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path, PurePath, PureWindowsPath

__all__ = ["LeadsOutside", "LinkCheck", "entry_is_link", "locate", "other_names"]

#: The most links any system follows for one path (Windows; others stop sooner). What lies
#: past that many cannot be vouched for, and is treated as leading outside.
_MAX_LINKS = 63

#: ``IO_REPARSE_TAG_MOUNT_POINT``: a directory junction, which ``os.lstat`` does not
#: follow and does not report as a symbolic link either.
_JUNCTION = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


class LeadsOutside(Exception):
    """A path leads out of the root. ``network`` when a link on it names another host."""

    def __init__(self, *, network: bool = False) -> None:
        super().__init__("leads outside")
        self.network = network


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION


def entry_is_link(entry: os.DirEntry[str]) -> bool:
    """Whether a directory entry is a link of either kind, without following it."""
    # A junction exists on Windows only, where the entry already carries this answer.
    return entry.is_symlink() or (
        os.name == "nt" and _is_link(entry.stat(follow_symlinks=False))
    )


def _literal(path: str) -> str:
    """``path`` in the form in which Windows takes every name as it is written.

    The text of a link is taken that way. A path handed to a call is not: ``nul`` is a
    device there, and past 260 characters there is nothing. In the ordinary form the
    question would be about another name than the one a link leads to.
    """
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    path = path.replace("/", "\\")
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def _has_an_ending(name: str) -> bool:
    """Whether Windows drops the end of ``name`` in a path it is given: dots and spaces."""
    return os.name == "nt" and name[-1] in ". "


def _without_ending(folder: str, name: str) -> str:
    """What such a name comes to. Where something does have it, with all or part of the
    ending, a link leads there and a call elsewhere, and neither is vouched for."""
    while name and _has_an_ending(name):
        if os.path.lexists(_literal(folder + name)):
            raise LeadsOutside(network=True)
        name = name[:-1]
    return name


def _target(link: str) -> tuple[PurePath, bool]:
    """Where a link points, as text, and whether that text names a network path.

    Windows hands an absolute target back in its ``\\\\?\\`` form, which is the same place
    as the ordinary spelling. It also drops ``name\\..`` from a target before looking at
    the disk, so that is dropped here too; elsewhere ``..`` is the parent of wherever
    ``name`` leads, and is left for :func:`locate` to walk.
    """
    text = os.readlink(link)
    if text.startswith("\\\\?\\"):
        rest = text[4:]
        if rest[:4].upper() == "UNC\\":
            text = "\\\\" + rest[4:]
        elif PureWindowsPath(rest).drive:
            text = rest
    if os.name == "nt":
        text = os.path.normpath(text)
    return PurePath(text), text.replace("\\", "/").startswith("//")


def _prefix(root: Path) -> str:
    text = str(root)
    return text if text.endswith(os.sep) else text + os.sep


def locate(root: Path, names: Iterable[str], known_as: tuple[Path, ...] = ()) -> Path | None:
    """The real path of ``root/names...``, or None when there is no such file.

    Walked one name at a time from ``root`` with ``lstat``, so a link is seen as a link and
    its target is read as text before anything follows it. A link whose target is still
    inside ``root`` is walked into; any step that would leave it raises
    :class:`LeadsOutside`. ``root`` must be resolved; ``known_as`` holds other names of it
    an absolute link may be written with (:func:`other_names`).

    What is returned contains no link, so opening it opens exactly what was checked.
    """
    base = _prefix(root)
    here: list[str] = []
    # How far over the root a ``..`` has climbed. ``../<name of the root>/x`` is inside
    # again, and the folders above the root are never looked at to find that out.
    above = 0
    links = 0
    missing = False
    following: list[str] = []
    pending: list[str | None] = [*names][::-1]
    while pending:
        name = pending.pop()
        if name is None:  # everything the innermost link stood for has been walked
            following.pop()
            continue
        if name in ("", "."):
            continue
        if name == "..":
            if here:
                here.pop()
            else:
                above = min(above + 1, len(root.parts) - 1)
            continue
        if above:
            if PurePath(name) != PurePath(root.parts[-above]):
                raise LeadsOutside
            above -= 1
            continue

        if _has_an_ending(name):
            name = _without_ending(base + "".join(f"{folder}{os.sep}" for folder in here), name)
            if not name:
                continue
        here.append(name)
        current = _literal(base + os.sep.join(here))
        try:
            if not _is_link(os.lstat(current)):
                continue
            target, network = _target(current)
        except (OSError, ValueError):
            # Nothing to open, but ``resolve`` goes on past a name that is not there, and a
            # ``..`` after it can still lead outside.
            missing = True
            continue
        if current in following:
            missing = True  # a circle: no file either, and ``resolve`` goes on past it too
            continue
        links += 1
        if links > _MAX_LINKS:
            raise LeadsOutside
        following.append(current)
        pending.append(None)
        here.pop()
        if target.root and not target.drive and not network:
            target = PurePath(root.drive + str(target))  # ``\x``: the root of this drive
        if network or target.anchor:
            for known in (root, *known_as):
                if target.is_relative_to(known):
                    target = target.relative_to(known)
                    break
            else:
                raise LeadsOutside(network=network)
            here.clear()
        pending.extend(reversed(target.parts))
    if above:
        raise LeadsOutside
    if missing:
        return None
    return Path(base + os.sep.join(here))


def other_names(given: Path, root: Path) -> tuple[Path, ...]:
    """What the scanning person calls ``root``, besides its resolved name.

    An absolute link inside a repository is written with the name its owner uses, and that
    name can go through a link or a mapped drive of its own. Both names here come from the
    person running this -- what they typed, and where their shell says it is -- and never
    from the repository. Each is kept only if it does lead to ``root``.
    """
    names = [Path(os.path.abspath(given))]
    shell = os.environ.get("PWD", "")
    try:
        if os.path.isabs(shell):
            names.append(Path(shell) / root.relative_to(os.path.realpath(shell)))
    except (OSError, ValueError):
        pass  # started somewhere else
    return tuple(
        name
        for name in dict.fromkeys(names)
        if name != root and Path(os.path.realpath(name)) == root
    )


class LinkCheck:
    """Whether paths under one root lead out of it.

    Made for one run and thrown away with it: it remembers the folders it found to be
    plain, so that a repository of many files is not walked from the top for each of them.
    """

    def __init__(self, root: Path, known_as: tuple[Path, ...] = ()) -> None:
        self.root = root
        self.known_as = known_as
        self._base = _prefix(root)
        self._plain: set[str] = {""}

    def leads_outside(self, rel: str) -> bool:
        """Whether following ``rel``, a repository-relative POSIX path, leaves the root."""
        return not self._is_plain(rel) and self._leads_outside(rel.split("/"))

    def path_leads_outside(self, path: Path) -> bool:
        """The same for an absolute path somebody wrote: an argument, a ``require``.

        False when it does not come through the root at all. Then no link of the repository
        is on it, and where it leads is for the caller to find out.
        """
        if os.name == "nt":
            path = Path(os.path.normpath(path))
        names = self._below_root(path)
        return names is not None and self._leads_outside(names)

    def _leads_outside(self, names: Iterable[str]) -> bool:
        try:
            locate(self.root, names, self.known_as)
        except LeadsOutside:
            return True
        return False

    def _is_plain(self, rel: str) -> bool:
        """Whether no link is on the way to ``rel`` nor at its end, if it is there."""
        folder = rel.rpartition("/")[0]
        if folder not in self._plain:
            walked = ""
            for name in folder.split("/"):
                walked = f"{walked}/{name}" if walked else name
                if walked not in self._plain:
                    if not self._is_plain_name(walked):
                        return False
                    self._plain.add(walked)
        return self._is_plain_name(rel)

    def _is_plain_name(self, rel: str) -> bool:
        if _has_an_ending(rel):
            return False  # not as plain as that; locate() looks into it
        try:
            return not _is_link(os.lstat(_literal(self._base + rel)))
        except (OSError, ValueError):
            return True  # nothing there, so nothing to follow

    def _below_root(self, path: Path) -> tuple[str, ...] | None:
        for known in (self.root, *self.known_as):
            if path.is_relative_to(known):
                return path.relative_to(known).parts
        # Another spelling of the way to the root (a link above it, a short name). Asked
        # from the outermost folder down, so the first one to land in the root was reached
        # without any link of the repository.
        for folder in reversed(path.parents):
            landed = Path(os.path.realpath(folder))
            if landed.is_relative_to(self.root):
                return landed.relative_to(self.root).parts + path.relative_to(folder).parts
        return None
