"""What is shared right now, and the steps that change it. Pure Python, no Qt.

Crenel exposes a folder (or file) to the VM by bind-mounting it into the
*share folder*, the one folder the VM's virtiofs share points at. What can be
shared is the user's own list of absolute paths (`Settings.items`), each
shared under its own name, which is why no two items may have the same name:

    /anywhere/on/the/host/ABC   --mount --bind-->   <share folder>/ABC

The kernel's own list of mounts (`/proc/self/mountinfo`) is therefore the
whole of Crenel's state. There is no database to drift out of step, and a
reboot, which drops every bind mount, puts every folder back to Hidden.

This module is shared by the window (which reads the state and previews the
steps) and the root helper (which carries the steps out and checks the
result). So both sides agree on what a state means and on what Apply will do.
See `helper.py` for how each step is executed safely.

**Why every share is built in a scratch spot and then moved in.** Ubuntu
marks the root filesystem "shared" (mount propagation), and virtiofsd runs in
its own mount namespace holding a linked copy of the share folder. That has
two consequences:

- A mount attached under the share folder is copied into virtiofsd's view at
  that moment, with the flags it has *then*. Making it read-only afterwards
  changes only the host's copy, and the VM's copy stays writable.
- A plain bind of a project joins the root filesystem's link group, so
  anything later mounted inside the share (the protected names) is mirrored
  back onto the real project on the host.

So a share is assembled complete (made private, read-only, protected) in
`STAGE_DIR`, a private tmpfs that nothing is linked to. Only then is it moved
into the share folder, which gives it a link group of its own, and the VM's
copy arrives finished. A change to an existing share is a fresh re-share,
never an in-place remount, because a remount would never reach the VM.

**Files.** The files on the list (an `AGENTS.md` that agents look for in a
project's parent folder, say) are listed after the folders, each Hidden or
Read, never Write. A shared one is built the same way, so the VM sees
`<share folder>/AGENTS.md` beside the folders. A file bind mount holds on to
the file itself (its inode), so a host editor that saves by writing a new
file and renaming it over the old one leaves the VM with the old text.
`classify` notices (`FolderState.current`), and the change shows as pending
until Apply shares the new file.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace

# -- modes --------------------------------------------------------------------

HIDDEN = "hidden"
READ = "read"
WRITE = "write"
MODES = (HIDDEN, READ, WRITE)
# The only modes a file can have: a shared file is never writable.
FILE_MODES = (HIDDEN, READ)

# What a row is: a folder, or a file (which is only ever shared read-only).
FOLDER = "folder"
FILE = "file"
KINDS = (FOLDER, FILE)

# Not a mode anyone can choose. It is what a folder is when something is
# mounted at its place in the share folder that Crenel would not have put
# there: another directory, a stack of mounts, a read-write mount inside it.
CONFLICT = "conflict"

MOUNTINFO = "/proc/self/mountinfo"

# Protected names: folders or files directly inside a project shared Write
# that are each bind-mounted onto themselves read-only. A mount point cannot
# be changed, renamed, removed or replaced from the VM. The list is the
# user's (`Settings.protected`); `.git` is the usual entry, so nothing in the
# VM can plant a hook, point git at other hooks or another git directory, or
# swap `.git` for one of its own. Only names directly inside the project are
# allowed: a deeper path could be got around by renaming its parent folder,
# which stays writable.
NAME_MAX = 255

# The helper's scratch spot (see the module docstring): a private tmpfs that
# exists only while the helper runs, readable by root alone.
STAGE_DIR = "/run/crenel-stage"


# -- mountinfo ------------------------------------------------------------------

_ESCAPE = re.compile(r"\\([0-7]{3})")


def unescape(text: str) -> str:
    """A mountinfo path with its octal escapes decoded (`\\040` is a space).

    The kernel escapes exactly space, tab, newline and backslash, and leaves
    every other byte as it is.
    """
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), text)


@dataclass(frozen=True)
class MountEntry:
    """One line of /proc/self/mountinfo, reduced to what Crenel needs."""

    mount_point: str
    # The mount's own options (field 6): "rw" or "ro" plus nosuid, nodev and
    # the rest. Not the superblock's options, which come after the "-".
    options: tuple[str, ...]

    @property
    def read_only(self) -> bool:
        return "ro" in self.options


def parse_mountinfo(text: str) -> list[MountEntry]:
    """Every mount in `text`, in the kernel's order (later mounts stack on top).

    A malformed line is skipped rather than fatal: the format is stable, and
    one surprise in it should not blank the whole window.
    """
    entries = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 10 or "-" not in fields[6:]:
            continue
        entries.append(MountEntry(unescape(fields[4]), tuple(fields[5].split(","))))
    return entries


def read_mountinfo(path: str = MOUNTINFO) -> list[MountEntry]:
    """The mounts this process can see.

    Read with surrogateescape, the same way `os` decodes a filename, so a
    project whose name is not valid UTF-8 still compares equal to its path.
    """
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        return parse_mountinfo(handle.read())


def mounts_under(entries: Iterable[MountEntry], path: str) -> list[MountEntry]:
    """The mounts at `path` or anywhere below it, in mountinfo order."""
    prefix = path.rstrip("/") + "/"
    return [e for e in entries if e.mount_point == path or e.mount_point.startswith(prefix)]


# -- the filesystem --------------------------------------------------------------


def item_name(path: str) -> str:
    """The name a listed item is shared under: its last path component."""
    return os.path.basename(path.rstrip("/"))


def item_kind(path: str) -> str | None:
    """FOLDER or FILE for what is at `path` (not following a final symlink), else None.

    None means it is gone, or is something that cannot be shared (a
    symlink, a device, a socket).
    """
    mode = _lstat_mode(path)
    if mode is None:
        return None
    if stat.S_ISDIR(mode):
        return FOLDER
    if stat.S_ISREG(mode):
        return FILE
    return None


def overlaps(first: str, second: str) -> bool:
    """Whether one of two normalized absolute paths is, or is inside, the other."""
    def inside(child: str, parent: str) -> bool:
        return child == parent or child.startswith(parent.rstrip("/") + "/")

    return inside(first, second) or inside(second, first)


def stray_entries(share: str, entries: Sequence[MountEntry]) -> list[str]:
    """What is in the share folder that Crenel did not put there, sorted.

    The VM sees everything in the share folder, and can write to whatever is
    not a read-only share. So the only things expected in it are Crenel's
    mounts, empty folders and empty files (mount points no longer in use, as
    after a reboot, which show the VM a name and nothing else). Anything else
    (a file with something in it, a symlink, a folder with something in it)
    is listed. A missing or unreadable share folder lists nothing.
    """
    try:
        names = os.listdir(share)
    except OSError:
        return []
    stray = []
    for name in names:
        path = os.path.join(share, name)
        if mounts_under(entries, path):
            continue
        try:
            info = os.lstat(path)
        except OSError:
            info = None
        if info is not None and stat.S_ISDIR(info.st_mode):
            try:
                if not os.listdir(path):
                    continue
            except OSError:
                pass
        if info is not None and stat.S_ISREG(info.st_mode) and info.st_size == 0:
            continue
        stray.append(name)
    return sorted(stray, key=str.casefold)


def valid_name(name: object) -> bool:
    """Whether `name` is one plain path component: no "/", no NUL, not "." or "..".

    The rule for an item's name (what it is called in the share folder) and
    for a protected name alike.
    """
    return (
        isinstance(name, str)
        and 0 < len(os.fsencode(name)) <= NAME_MAX
        and "/" not in name
        and "\0" not in name
        and name not in (".", "..")
    )


def _lstat_mode(path: str) -> int | None:
    try:
        return os.lstat(path).st_mode
    except OSError:
        return None


def find_targets(source: str, names: Iterable[str]) -> tuple[str, ...]:
    """The protected `names` that the project at `source` really has, sorted.

    A name counts as a directory or as a file (`.git` is a file in a worktree
    or a submodule, whose `gitdir:` line could otherwise be pointed somewhere
    else). A symlink is never followed: a bind mount over a link target would
    protect something other than the project.
    """
    found = []
    for name in names:
        mode = _lstat_mode(os.path.join(source, name))
        if mode is not None and (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            found.append(name)
    return tuple(sorted(set(found)))


def same_dir(first: str, second: str) -> bool:
    """Whether two paths are the same folder or file (same device and inode)."""
    try:
        a, b = os.stat(first), os.stat(second)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


# -- one row's state ------------------------------------------------------------


@dataclass(frozen=True)
class FolderState:
    """What the VM can see of one folder, or (`kind` FILE) one file, right now.

    `protections` are the read-only protected names mounted in place (sorted),
    and `targets` the ones on the list that this folder has; a file has
    neither. `detail` explains a CONFLICT and is empty otherwise. `current`
    says whether a shared file is still the file at its listed path: it is
    not once that file has been replaced (saved by writing a new file and
    renaming it) or deleted, and the VM then still sees the old one.

    `path` is the item's listed path, or "" for something mounted in the
    share folder that is not on the list (which can only be hidden).
    `exists` says whether a plain folder or file of `kind` is at `path`.
    """

    name: str
    mode: str
    protections: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    detail: str = ""
    kind: str = FOLDER
    current: bool = True
    path: str = ""
    exists: bool = True


# Why a row that is not on the list shows up at all.
UNLISTED = "Shared, but not on Crenel's list: it can only be hidden."


def classify(
    name: str,
    source: str,
    share: str,
    entries: Sequence[MountEntry],
    protected: Sequence[str],
    *,
    kind: str = FOLDER,
    is_same_dir: Callable[[str, str], bool] = same_dir,
    targets: Callable[[str, Sequence[str]], tuple[str, ...]] = find_targets,
) -> FolderState:
    """Work out `name`'s mode from the mounts at and below `<share>/<name>`.

    `source` is the item's listed path, the one that should be mounted
    there, or "" for a name that is not on the list: mounted, that is a
    CONFLICT, since Crenel cannot tell what it is.

    A mount inside the folder counts as a protection if it is a read-only
    bind of something directly inside the folder onto itself, whether or
    not that name is on the `protected` list right now. One left over from
    an older list then shows as a change to apply, not as a conflict.

    A file is HIDDEN, READ (one read-only mount, `current` or not) or a
    CONFLICT.
    """
    state = _classify(name, source, share, entries, protected, kind, is_same_dir, targets)
    return replace(state, path=source)


def _classify(
    name: str,
    source: str,
    share: str,
    entries: Sequence[MountEntry],
    protected: Sequence[str],
    kind: str,
    is_same_dir: Callable[[str, str], bool],
    targets: Callable[[str, Sequence[str]], tuple[str, ...]],
) -> FolderState:
    destination = os.path.join(share, name)
    under = mounts_under(entries, destination)
    if not source:
        mode = CONFLICT if under else HIDDEN
        return FolderState(name, mode, detail=UNLISTED if under else "", kind=kind)
    if kind == FILE:
        if not under:
            return FolderState(name, HIDDEN, kind=FILE)
        if len(under) > 1 or under[0].mount_point != destination:
            return FolderState(
                name, CONFLICT, detail=f"Unexpected mounts at {destination}.", kind=FILE
            )
        if not under[0].read_only:
            return FolderState(
                name, CONFLICT, detail=f"{destination} is mounted read-write.", kind=FILE
            )
        return FolderState(name, READ, kind=FILE, current=is_same_dir(destination, source))

    found_targets = targets(source, protected)
    if not under:
        return FolderState(name, HIDDEN, targets=found_targets)

    main = [e for e in under if e.mount_point == destination]
    subs = [e for e in under if e.mount_point != destination]

    def conflict(detail: str) -> FolderState:
        return FolderState(name, CONFLICT, targets=found_targets, detail=detail)

    if not main:
        return conflict(f"Something is mounted inside {destination}, but not the folder.")
    if len(main) > 1:
        return conflict(f"{len(main)} mounts are stacked on {destination}.")
    if not is_same_dir(destination, source):
        return conflict(f"{destination} is mounted from somewhere other than {source}.")

    protections = []
    for entry in subs:
        relative = os.path.relpath(entry.mount_point, destination)
        if (
            not valid_name(relative)
            or not entry.read_only
            or relative in protections
            or not is_same_dir(entry.mount_point, os.path.join(source, relative))
        ):
            return conflict(f"Unexpected mount inside the folder: {entry.mount_point}")
        protections.append(relative)
    mode = READ if main[0].read_only else WRITE
    return FolderState(name, mode, tuple(sorted(protections)), found_targets)


def _mounted_names(share: str, entries: Iterable[MountEntry]) -> set[str]:
    """The names directly under `share` that something is mounted at or below."""
    prefix = share.rstrip("/") + "/"
    return {
        entry.mount_point[len(prefix):].split("/")[0]
        for entry in entries
        if entry.mount_point.startswith(prefix)
    }


def _is_file(path: str) -> bool:
    mode = _lstat_mode(path)
    return mode is not None and stat.S_ISREG(mode)


def read_states(
    items: Sequence[str], share: str, protected: Sequence[str]
) -> dict[str, FolderState]:
    """Every row's state, by name: the folders, then the files.

    The rows are the listed `items` (absolute paths, each shown under its
    last component; a second item with a name already taken is skipped),
    plus anything mounted directly under `share` that is not on the list,
    so it can still be hidden. An item that is gone (or is now a symlink)
    keeps its row, with `exists` False, its kind taken from what is mounted
    for it, if anything. Each group is sorted by name.
    """
    entries = read_mountinfo()
    rows: dict[str, tuple[str, str, bool]] = {}
    for path in items:
        name = item_name(path)
        if not valid_name(name) or name in rows:
            continue
        kind = item_kind(path)
        exists = kind is not None
        if kind is None:
            kind = FILE if _is_file(os.path.join(share, name)) else FOLDER
        rows[name] = (path, kind, exists)
    for name in _mounted_names(share, entries):
        if name not in rows:
            kind = FILE if _is_file(os.path.join(share, name)) else FOLDER
            rows[name] = ("", kind, False)
    ordered = sorted(rows, key=lambda n: (rows[n][1] == FILE, n.casefold(), n))
    states = {}
    for name in ordered:
        path, kind, exists = rows[name]
        state = classify(name, path, share, entries, protected, kind=kind)
        states[name] = replace(state, exists=exists)
    return states


def expected_protections(mode: str, targets: Sequence[str]) -> tuple[str, ...]:
    """The protections a folder in `mode` with these `targets` should have."""
    return tuple(sorted(targets)) if mode == WRITE else ()


def needs_change(state: FolderState, desired: str) -> bool:
    """Whether Apply has anything to do to make `state` match `desired`."""
    if state.mode != desired:
        return True
    if desired != HIDDEN and not state.current:
        return True
    return state.protections != expected_protections(desired, state.targets)


# -- the steps that change it ------------------------------------------------------

UMOUNT = "umount"
RMDIR = "rmdir"
MKDIR = "mkdir"
BIND = "bind"
PRIVATE = "private"
READONLY = "readonly"
MOVE = "move"
BIND_FILE = "bind-file"
MKFILE = "mkfile"
UNLINK = "unlink"


@dataclass(frozen=True)
class Step:
    """One thing the helper does. `source` is used by BIND, BIND_FILE and MOVE."""

    kind: str
    path: str
    source: str = ""


@dataclass(frozen=True)
class Change:
    """One folder (or, with `kind` FILE, one file) Apply is asked to put into `mode`.

    `path` is the item's listed path, shared as `<share>/<name>`. It is ""
    only for a name not on the list, which can only be hidden.
    """

    name: str
    mode: str
    kind: str = FOLDER
    path: str = ""


@dataclass
class FolderPlan:
    change: Change
    steps: list[Step] = field(default_factory=list)

    @property
    def uses_stage(self) -> bool:
        return any(step.kind == MOVE for step in self.steps)


def _deepest_first(entries: Sequence[MountEntry]) -> list[MountEntry]:
    """Unmount order: inner mounts before outer ones, top of a stack first."""
    indexed = list(enumerate(entries))
    indexed.sort(key=lambda pair: (pair[1].mount_point.count("/"), pair[0]), reverse=True)
    return [entry for _index, entry in indexed]


def plan_share(
    change: Change,
    share: str,
    protected: Sequence[str],
    entries: Sequence[MountEntry],
    *,
    stage: str = STAGE_DIR,
    is_same_dir: Callable[[str, str], bool] = same_dir,
    targets: Callable[[str, Sequence[str]], tuple[str, ...]] = find_targets,
) -> FolderPlan:
    """The steps that take one folder or file from what `entries` says to `change.mode`.

    Whatever it was, everything mounted for it in the share folder comes off
    first, deepest first. Hidden stops there and removes the empty mount
    point. Read and Write then build the share complete in the scratch spot
    and move it into the share folder, so the VM never sees it half-made. See
    the module docstring for why a share is never adjusted in place. A file
    gets no protections. Only Hidden can do without `change.path`.
    """
    is_file = change.kind == FILE
    bind, make, remove = (BIND_FILE, MKFILE, UNLINK) if is_file else (BIND, MKDIR, RMDIR)
    destination = os.path.join(share, change.name)
    source = change.path
    staged = os.path.join(stage, change.name)
    plan = FolderPlan(change)
    steps = plan.steps

    steps.extend(
        Step(UMOUNT, e.mount_point) for e in _deepest_first(mounts_under(entries, destination))
    )
    if change.mode == HIDDEN:
        steps.append(Step(remove, destination))
        return plan

    if not source:
        raise ValueError(f"{change.name} is not on the list, so it can only be hidden")
    steps.append(Step(bind, staged, source))
    steps.append(Step(PRIVATE, staged))
    if change.mode == READ:
        steps.append(Step(READONLY, staged))
    if not is_file:
        state = classify(
            change.name, source, share, entries, protected,
            is_same_dir=is_same_dir, targets=targets,
        )
        for relative in expected_protections(change.mode, state.targets):
            path = os.path.join(staged, relative)
            steps.append(Step(BIND, path, path))
            steps.append(Step(READONLY, path))
    steps.append(Step(make, destination))
    steps.append(Step(MOVE, destination, staged))
    return plan


def plan_changes(
    changes: Iterable[Change],
    share: str,
    protected: Sequence[str],
    entries: Sequence[MountEntry],
    *,
    stage: str = STAGE_DIR,
    **probes,
) -> list[FolderPlan]:
    """`plan_share` for every change, in the order given."""
    return [plan_share(c, share, protected, entries, stage=stage, **probes) for c in changes]


def stage_setup_commands(stage: str = STAGE_DIR) -> list[str]:
    """The scratch spot's creation, as commands (for the preview)."""
    path = shlex.quote(stage)
    return [
        f"mkdir -m 700 {path}",
        f"mount -t tmpfs -o mode=700,nosuid,nodev,noexec crenel-stage {path}",
        f"mount --make-private {path}",
    ]


def stage_teardown_commands(stage: str = STAGE_DIR) -> list[str]:
    path = shlex.quote(stage)
    return [f"umount -l {path}", f"rmdir {path}"]


def render_step(step: Step, force: bool = False) -> str:
    """`step` as the shell command that does the same thing.

    The helper does not run these: it makes the system calls itself, through
    file descriptors (see helper.py). These are for reading, in the Show
    Commands preview and in error messages.
    """
    path = shlex.quote(step.path)
    if step.kind == UMOUNT:
        return f"umount {'-l ' if force else ''}{path}"
    if step.kind == RMDIR:
        return f"rmdir {path}"
    if step.kind == MKDIR:
        return f"mkdir {path}"
    if step.kind in (BIND, BIND_FILE):
        return f"mount --bind {shlex.quote(step.source)} {path}"
    if step.kind == MKFILE:
        return f"touch {path}"
    if step.kind == UNLINK:
        return f"rm {path}"
    if step.kind == PRIVATE:
        return f"mount --make-private {path}"
    if step.kind == READONLY:
        return f"mount -o remount,bind,ro {path}"
    if step.kind == MOVE:
        return f"mount --move {shlex.quote(step.source)} {path}"
    raise ValueError(f"unknown step {step.kind!r}")
