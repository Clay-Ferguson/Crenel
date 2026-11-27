"""shares.py: reading the mount table, a folder's state, and the steps to change it."""

from __future__ import annotations

import os

from crenel.shares import (
    BIND,
    BIND_FILE,
    CONFLICT,
    FILE,
    FOLDER,
    HIDDEN,
    MKDIR,
    MKFILE,
    MOVE,
    PRIVATE,
    READ,
    READONLY,
    RMDIR,
    UMOUNT,
    UNLINK,
    UNLISTED,
    WRITE,
    Change,
    FolderState,
    MountEntry,
    Step,
    classify,
    find_targets,
    item_kind,
    item_name,
    needs_change,
    overlaps,
    parse_mountinfo,
    plan_changes,
    plan_share,
    read_states,
    render_step,
    stray_entries,
    unescape,
)

ROOT = "/home/me/projects"
SHARE = "/home/me/vm-share"
STAGE = "/run/crenel-stage"
GIT = (".git",)

MOUNTINFO = (
    "22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n"
    "90 22 259:2 /home/me/projects/My\\040App /home/me/vm-share/My\\040App "
    "ro,nosuid,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n"
    "garbage line\n"
)


def entry(path, ro=False):
    return MountEntry(path, ("ro" if ro else "rw", "relatime"))


def same(_a, _b):
    return True


def differ(_a, _b):
    return False


def targets(found=GIT):
    """A stand-in for `find_targets`: the project has `found`."""
    return lambda _source, names: tuple(sorted(n for n in found if n in names))


def test_unescape():
    assert unescape("a\\040b\\011c\\134d") == "a b\tc\\d"


def test_parse_mountinfo_reads_the_mount_point_and_its_own_options():
    entries = parse_mountinfo(MOUNTINFO)
    assert len(entries) == 2  # the garbage line is skipped
    assert entries[1].mount_point == "/home/me/vm-share/My App"
    assert entries[1].read_only and not entries[0].read_only


def test_item_name_and_kind(projects):
    root, _share = projects
    assert item_name("/a/b/My App") == "My App"
    assert item_kind(os.path.join(root, "ABC")) == FOLDER
    assert item_kind(os.path.join(root, "notes.txt")) == FILE  # any file, not just Markdown
    assert item_kind(os.path.join(root, "link-to-DEF")) is None  # a symlink is never followed
    assert item_kind(os.path.join(root, "missing")) is None


def test_overlaps():
    assert overlaps("/a/b", "/a/b") and overlaps("/a/b/c", "/a/b") and overlaps("/a", "/a/b")
    assert not overlaps("/a/bc", "/a/b") and not overlaps("/a/b", "/a/c")


def test_find_targets(projects):
    root, _share = projects
    assert find_targets(os.path.join(root, "ABC"), GIT) == GIT
    assert find_targets(os.path.join(root, "ABC"), ()) == ()
    assert find_targets(os.path.join(root, "DEF"), GIT) == ()


def test_find_targets_takes_folders_and_files_but_never_a_symlink(tmp_path):
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text("gitdir: elsewhere\n")
    (tmp_path / "wt" / ".vscode").mkdir()
    (tmp_path / "wt" / ".envrc").write_text("use nix\n")
    names = (".vscode", ".git", "Makefile", ".envrc", ".git")
    assert find_targets(str(tmp_path / "wt"), names) == (".envrc", ".git", ".vscode")
    (tmp_path / "linked").mkdir()
    os.symlink("/etc", tmp_path / "linked" / ".git")
    assert find_targets(str(tmp_path / "linked"), GIT) == ()


def classify_with(entries, is_same_dir=same, found=GIT, protected=GIT):
    return classify(
        "ABC", ROOT + "/ABC", SHARE, entries, protected,
        is_same_dir=is_same_dir, targets=targets(found),
    )


def test_classify_hidden_read_write():
    assert classify_with([]).mode == HIDDEN
    assert classify_with([entry(SHARE + "/ABC", ro=True)]).mode == READ
    state = classify_with(
        [
            entry(SHARE + "/ABC"),
            entry(SHARE + "/ABC/.git", ro=True),
        ]
    )
    assert state.mode == WRITE and state.protections == GIT


def test_a_sibling_with_a_longer_name_is_not_inside():
    assert classify_with([entry(SHARE + "/ABCD")]).mode == HIDDEN


def test_classify_conflicts():
    assert classify_with([entry(SHARE + "/ABC")], is_same_dir=differ).mode == CONFLICT
    assert classify_with([entry(SHARE + "/ABC"), entry(SHARE + "/ABC")]).mode == CONFLICT
    assert classify_with([entry(SHARE + "/ABC/sub")]).mode == CONFLICT
    rw_git = [entry(SHARE + "/ABC"), entry(SHARE + "/ABC/.git")]
    assert classify_with(rw_git).mode == CONFLICT
    # Only names directly inside the project are protections, never deeper.
    old = [entry(SHARE + "/ABC"), entry(SHARE + "/ABC/.git/hooks", ro=True)]
    assert classify_with(old).mode == CONFLICT


def test_a_protection_must_be_the_project_s_own():
    """A read-only mount of something else is not a protection."""
    sub = SHARE + "/ABC/.git"
    foreign = [entry(SHARE + "/ABC"), entry(sub, ro=True)]
    assert classify_with(foreign, is_same_dir=lambda a, _b: a != sub).mode == CONFLICT


def test_a_protection_no_longer_listed_is_a_change_not_a_conflict():
    shared = [entry(SHARE + "/ABC"), entry(SHARE + "/ABC/.envrc", ro=True)]
    state = classify_with(shared, found=(".envrc", ".git"), protected=GIT)
    assert state.mode == WRITE
    assert state.protections == (".envrc",) and state.targets == GIT
    assert needs_change(state, WRITE)


def test_needs_change_counts_protections():
    write_bare = FolderState("ABC", WRITE, (), GIT)
    assert needs_change(write_bare, WRITE)
    assert not needs_change(FolderState("ABC", WRITE), WRITE)
    assert not needs_change(FolderState("ABC", WRITE, GIT, GIT), WRITE)
    assert needs_change(FolderState("ABC", WRITE, GIT), WRITE)  # taken off the list
    assert needs_change(FolderState("ABC", READ), WRITE)
    assert not needs_change(FolderState("ABC", HIDDEN, targets=GIT), HIDDEN)
    assert not needs_change(FolderState("ABC", READ, targets=GIT), READ)


def plan(mode, entries, protected=GIT, found=GIT, is_same_dir=same):
    return plan_share(
        Change("ABC", mode, FOLDER, ROOT + "/ABC"), SHARE, protected, entries,
        stage=STAGE, is_same_dir=is_same_dir, targets=targets(found),
    ).steps


D = SHARE + "/ABC"
S = STAGE + "/ABC"
SRC = ROOT + "/ABC"


def test_hidden_to_read_is_built_read_only_then_moved_in():
    assert plan(READ, []) == [
        Step(BIND, S, SRC),
        Step(PRIVATE, S),
        Step(READONLY, S),
        Step(MKDIR, D),
        Step(MOVE, D, S),
    ]


def test_hidden_to_write_gets_its_protections_before_it_is_moved_in():
    assert plan(WRITE, []) == [
        Step(BIND, S, SRC),
        Step(PRIVATE, S),
        Step(BIND, S + "/.git", S + "/.git"),
        Step(READONLY, S + "/.git"),
        Step(MKDIR, D),
        Step(MOVE, D, S),
    ]


def test_write_protects_every_listed_name_the_project_has():
    steps = plan(WRITE, [], protected=(".git", ".envrc", "Makefile"), found=(".envrc", ".git"))
    assert steps[2:6] == [
        Step(BIND, S + "/.envrc", S + "/.envrc"),
        Step(READONLY, S + "/.envrc"),
        Step(BIND, S + "/.git", S + "/.git"),
        Step(READONLY, S + "/.git"),
    ]
    assert steps[6:] == [Step(MKDIR, D), Step(MOVE, D, S)]


def test_write_without_protections():
    expected = [Step(BIND, S, SRC), Step(PRIVATE, S), Step(MKDIR, D), Step(MOVE, D, S)]
    assert plan(WRITE, [], found=()) == expected
    assert plan(WRITE, [], protected=()) == expected


def test_nothing_is_ever_changed_in_place():
    """A remount would change only the host's copy, never the VM's, so every
    change to a share takes it down and builds it again."""
    shared = [entry(D), entry(D + "/.git", ro=True)]
    for mode in (READ, WRITE):
        steps = plan(mode, shared, protected=GIT if mode == READ else ())
        assert steps[:2] == [Step(UMOUNT, D + "/.git"), Step(UMOUNT, D)]
        assert steps[-1] == Step(MOVE, D, S)
    assert not [s for s in plan(WRITE, [entry(D, ro=True)]) if s.path == D and s.kind == READONLY]


def test_hide_unmounts_deepest_first_then_removes_the_folder():
    entries = [entry(D), entry(D + "/.git", ro=True)]
    expected = [Step(UMOUNT, D + "/.git"), Step(UMOUNT, D), Step(RMDIR, D)]
    assert plan(HIDDEN, entries) == expected


def test_a_conflict_is_replaced():
    steps = plan(READ, [entry(D)], is_same_dir=differ)
    assert steps[:2] == [Step(UMOUNT, D), Step(BIND, S, SRC)]


def test_render_step_quotes_paths():
    bind = render_step(Step(BIND, "/s/My App", "/p/My App"))
    assert bind == "mount --bind '/p/My App' '/s/My App'"
    assert render_step(Step(UMOUNT, "/s/x"), force=True) == "umount -l /s/x"
    assert render_step(Step(READONLY, "/s/x")) == "mount -o remount,bind,ro /s/x"
    assert render_step(Step(MOVE, "/s/x", "/run/st/x")) == "mount --move /run/st/x /s/x"
    assert render_step(Step(PRIVATE, "/run/st/x")) == "mount --make-private /run/st/x"


def test_stray_entries_allows_only_mounts_and_empty_folders_and_files(tmp_path):
    share = tmp_path / "vm-share"
    (share / "unused").mkdir(parents=True)          # an empty mount point: fine
    (share / "ABC").mkdir()
    (share / "ABC" / "file").write_text("x")       # a share: its mount is listed below
    (share / "full").mkdir()
    (share / "full" / "file").write_text("x")      # a folder with something in it
    (share / "notes.txt").write_text("x")
    (share / ".hidden").write_text("x")
    (share / "OLD.md").write_text("")             # an empty file mount point: fine
    os.symlink(share / "unused", share / "link")    # a link, even to an empty folder
    entries = [entry(str(share / "ABC"))]
    assert stray_entries(str(share), entries) == [".hidden", "full", "link", "notes.txt"]
    assert stray_entries(str(tmp_path / "missing"), []) == []



# -- not on the list ---------------------------------------------------------------


def test_a_name_not_on_the_list_is_hidden_or_a_conflict():
    assert classify("old", "", SHARE, [], GIT).mode == HIDDEN
    state = classify("old", "", SHARE, [entry(SHARE + "/old", ro=True)], GIT, is_same_dir=same)
    assert state.mode == CONFLICT and state.detail == UNLISTED and state.path == ""


def test_a_name_not_on_the_list_can_only_be_hidden():
    shared = [entry(SHARE + "/old"), entry(SHARE + "/old/.git", ro=True)]
    steps = plan_share(Change("old", HIDDEN), SHARE, GIT, shared, stage=STAGE).steps
    assert steps == [
        Step(UMOUNT, SHARE + "/old/.git"), Step(UMOUNT, SHARE + "/old"), Step(RMDIR, SHARE + "/old")
    ]
    try:
        plan_share(Change("old", READ), SHARE, GIT, shared, stage=STAGE)
    except ValueError:
        pass
    else:
        raise AssertionError("a share with no path was planned")


# -- files -----------------------------------------------------------------------------


F = SHARE + "/AGENTS.md"
FS = STAGE + "/AGENTS.md"
FSRC = ROOT + "/AGENTS.md"


def classify_file_with(entries, is_same_dir=same):
    return classify("AGENTS.md", FSRC, SHARE, entries, GIT, kind=FILE, is_same_dir=is_same_dir)


def test_classify_file():
    assert classify_file_with([]) == FolderState("AGENTS.md", HIDDEN, kind=FILE, path=FSRC)
    read = FolderState("AGENTS.md", READ, kind=FILE, path=FSRC)
    assert classify_file_with([entry(F, ro=True)]) == read
    stale = classify_file_with([entry(F, ro=True)], is_same_dir=differ)
    assert stale.mode == READ and not stale.current
    assert classify_file_with([entry(F)]).mode == CONFLICT  # read-write
    assert classify_file_with([entry(F, ro=True), entry(F, ro=True)]).mode == CONFLICT
    assert classify_file_with([entry(SHARE + "/AGENTS.mdx", ro=True)]).mode == HIDDEN


def test_needs_change_for_a_file():
    def state(mode, current=True):
        return FolderState("a.md", mode, kind=FILE, current=current)

    assert not needs_change(state(HIDDEN), HIDDEN)
    assert not needs_change(state(READ), READ)
    assert needs_change(state(READ, current=False), READ)  # replaced on the host
    assert not needs_change(state(HIDDEN, current=False), HIDDEN)
    assert needs_change(state(HIDDEN), READ)
    assert needs_change(state(READ), HIDDEN)
    assert needs_change(state(CONFLICT), READ)


def test_read_states_lists_folders_then_files_from_anywhere(projects):
    root, share = projects
    os.mkdir(share)
    elsewhere = os.path.join(os.path.dirname(root), "elsewhere")
    items = [
        os.path.join(root, "AGENTS.md"),
        os.path.join(elsewhere, "xyz"),
        os.path.join(root, "ghi"),
        os.path.join(elsewhere, "readme.txt"),
        os.path.join(root, "ABC"),
        os.path.join(elsewhere, "ABC"),        # a second ABC: skipped
        os.path.join(root, "gone"),            # missing: kept, as a folder
        os.path.join(root, "link-to-DEF"),     # a symlink: kept, never followed
    ]
    states = read_states(items, share, GIT)
    assert list(states) == ["ABC", "ghi", "gone", "link-to-DEF", "xyz", "AGENTS.md", "readme.txt"]
    assert [s.kind for s in states.values()] == [FOLDER] * 5 + [FILE] * 2
    assert all(s.mode == HIDDEN for s in states.values())
    assert states["ABC"].path == os.path.join(root, "ABC") and states["ABC"].targets == GIT
    assert states["AGENTS.md"].targets == ()
    assert [n for n, s in states.items() if not s.exists] == ["gone", "link-to-DEF"]


def test_read_states_lists_what_is_mounted_but_not_on_the_list(projects):
    root, share = projects
    os.mkdir(share)
    states = read_states([os.path.join(root, "ABC")], share, GIT)
    assert list(states) == ["ABC"]  # nothing is mounted here, so no extra rows


def file_plan(mode, entries):
    return plan_share(
        Change("AGENTS.md", mode, FILE, FSRC), SHARE, GIT, entries, stage=STAGE
    ).steps


def test_a_file_is_built_read_only_then_moved_in():
    assert file_plan(READ, []) == [
        Step(BIND_FILE, FS, FSRC),
        Step(PRIVATE, FS),
        Step(READONLY, FS),
        Step(MKFILE, F),
        Step(MOVE, F, FS),
    ]
    assert file_plan(READ, [entry(F, ro=True)])[0] == Step(UMOUNT, F)  # a fresh re-share


def test_hiding_a_file_unmounts_it_and_removes_the_mount_point():
    assert file_plan(HIDDEN, [entry(F, ro=True)]) == [Step(UMOUNT, F), Step(UNLINK, F)]


def test_plan_changes_plans_files_and_folders_alike():
    plans = plan_changes(
        [Change("ABC", READ, FOLDER, SRC), Change("AGENTS.md", READ, FILE, FSRC)], SHARE, GIT, [],
        stage=STAGE, is_same_dir=same, targets=targets(),
    )
    assert plans[0].steps[0] == Step(BIND, S, SRC)
    assert plans[1].steps[0] == Step(BIND_FILE, FS, FSRC)
    assert all(plan.uses_stage for plan in plans)


def test_render_file_steps():
    assert render_step(Step(BIND_FILE, FS, FSRC)) == f"mount --bind {FSRC} {FS}"
    assert render_step(Step(MKFILE, "/s/My Notes.md")) == "touch '/s/My Notes.md'"
    assert render_step(Step(UNLINK, F)) == f"rm {F}"
