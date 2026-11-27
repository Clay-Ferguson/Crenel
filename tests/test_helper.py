"""helper.py without root: what a request has to look like to be accepted.

The mounting itself is tested for real in test_helper_namespace.py.
"""

from __future__ import annotations

import os

import pytest

from crenel import helper
from crenel.helper import (
    MS_BIND,
    MS_NODEV,
    MS_NOSUID,
    MS_RDONLY,
    MS_RELATIME,
    MS_REMOUNT,
    MS_STRICTATIME,
    RequestError,
    _desired_exposure,
    caller_ids,
    exposure,
    open_nofollow,
    remount_flags,
    valid_name,
    validate_request,
)
from crenel.shares import (
    CONFLICT,
    FILE,
    HIDDEN,
    READ,
    WRITE,
    FolderState,
    MountEntry,
)

UID = os.getuid()


def change(root, name, mode, kind="folder", path=""):
    return {"name": name, "path": path or os.path.join(root, name), "mode": mode, "kind": kind}


def request(root, share, **overrides):
    data = {
        "protocol": 4,
        "share": share,
        "protected": [".git"],
        "force": False,
        "changes": [change(root, "ABC", "write")],
    }
    data.update(overrides)
    return data


@pytest.fixture
def folders(projects):
    root, share = projects
    os.mkdir(share)
    return root, share


def test_a_good_request(folders):
    root, share = folders
    parsed = validate_request(request(root, share), UID)
    assert parsed.share == share
    assert parsed.changes[0].name == "ABC" and parsed.changes[0].path == root + "/ABC"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "x\0y", "n" * 256, 7, None])
def test_bad_names(name):
    assert not valid_name(name)


def test_good_names():
    assert valid_name("My App") and valid_name("a.b") and valid_name("\udcff")


def refused(data, uid=UID):
    with pytest.raises(RequestError) as caught:
        validate_request(data, uid)
    return str(caught.value)


def test_refuses_a_bad_share_folder(folders, tmp_path):
    root, share = folders
    assert "absolute" in refused(request(root, "vm-share"))
    assert "normalized" in refused(request(root, share + "/"))
    assert "normalized" in refused(request(root, share + "/../vm-share"))
    os.symlink(share, tmp_path / "link")
    assert "symlink" in refused(request(root, str(tmp_path / "link")))
    assert "not owned by you" in refused(request(root, share), uid=UID + 1)


def test_refuses_bad_item_paths(folders, tmp_path):
    root, share = folders

    def paths(path, name="ABC", mode="read", kind="folder"):
        return request(root, share, changes=[change(root, name, mode, kind, path)])

    assert "absolute" in refused(paths("projects/ABC"))
    assert "normalized" in refused(paths(root + "/./ABC"))
    assert "normalized" in refused(paths(root + "/ABC/"))
    assert "does not end in" in refused(paths(root + "/DEF"))
    os.symlink(root, tmp_path / "link")
    assert "symlink" in refused(paths(str(tmp_path / "link" / "ABC")))
    assert "symlink" in refused(paths(root + "/link-to-DEF", "link-to-DEF"))
    assert "cannot be used" in refused(paths(root + "/missing", "missing"))
    assert "not a folder" in refused(paths(root + "/AGENTS.md", "AGENTS.md"))
    assert "not a regular file" in refused(paths(root + "/ABC", kind="file"))
    os.mkdir(os.path.join(share, "inner"))
    assert "contain each other" in refused(paths(share + "/inner", "inner"))
    above = os.path.dirname(share)
    assert "contain each other" in refused(paths(above, os.path.basename(above)))


def test_an_item_must_be_yours_but_the_folders_above_it_need_not_be(folders):
    root, _share = folders
    with pytest.raises(RequestError, match="not owned by you"):
        helper.check_path(root + "/ABC", UID + 1, "folder")
    with pytest.raises(RequestError, match="not owned by you"):
        helper.check_path(root + "/AGENTS.md", UID + 1, "file", folder=False)
    # The folders above it (/, /tmp...) belong to root, and that is fine.
    assert helper.check_path(root + "/ABC", UID, "folder") == root + "/ABC"


def test_hiding_needs_no_path_and_no_item(folders):
    root, share = folders
    gone = change(root, "gone", "hidden")
    unlisted = {"name": "old", "path": None, "mode": "hidden", "kind": "folder"}
    parsed = validate_request(request(root, share, changes=[gone, unlisted]), UID)
    assert [(c.name, c.path) for c in parsed.changes] == [("gone", root + "/gone"), ("old", "")]
    for mode in ("read", "write"):
        no_path = {"name": "old", "path": None, "mode": mode, "kind": "folder"}
        assert "only be hidden" in refused(request(root, share, changes=[no_path]))
    # Hidden still checks the path's form.
    assert "does not end in" in refused(
        request(root, share, changes=[change(root, "gone", "hidden", path=root + "/other")])
    )


def test_refuses_bad_changes(folders):
    root, share = folders

    def with_changes(*items):
        return request(root, share, changes=list(items))

    assert "folder name" in refused(with_changes(change(root, "..", "read", path=root)))
    assert "one of" in refused(with_changes(change(root, "ABC", "admin")))
    assert "one of" in refused(with_changes(change(root, "ABC", "read", "disk")))
    assert "one of" in refused(with_changes({"name": "ABC", "mode": "read"}))
    twice = [change(root, "ABC", "read"), change(root, "ABC", "write")]
    assert "twice" in refused(with_changes(*twice))
    assert "protocol" in refused(request(root, share, protocol=3))
    assert "true or false" in refused(request(root, share, force="yes"))
    assert "JSON object" in refused([])


def test_file_changes(folders):
    root, share = folders

    def files(*items):
        return request(root, share, changes=[change(root, *item) for item in items])

    parsed = validate_request(files(("AGENTS.md", "read", "file"), ("ABC", "write", "folder")), UID)
    assert [(c.name, c.mode, c.kind) for c in parsed.changes] == [
        ("AGENTS.md", "read", "file"), ("ABC", "write", "folder"),
    ]
    # Any regular file can be shared, read-only.
    assert validate_request(files(("notes.txt", "read", "file")), UID).changes[0].kind == "file"
    assert "only be hidden or read" in refused(files(("AGENTS.md", "write", "file")))
    assert "only be hidden or read" in refused(files(("notes.txt", "write", "file")))
    assert "twice" in refused(files(("x.md", "hidden", "file"), ("x.md", "hidden", "folder")))
    many = [(f"n{i}.md", "hidden", "file") for i in range(helper.MAX_FILES + 1)]
    assert "At most" in refused(files(*many))


def test_file_exposure_ranks():
    def state(mode, current=True):
        return FolderState("a.md", mode, kind=FILE, current=current)

    assert exposure(state(HIDDEN)) == 0
    assert exposure(state(READ)) == 1
    assert exposure(state(READ, current=False)) == 1
    assert exposure(state(CONFLICT)) == 4
    assert _desired_exposure(READ, ()) == 1 and _desired_exposure(HIDDEN, ()) == 0


def test_the_protected_names(folders):
    root, share = folders
    names = [".git", ".envrc", "My Notes"]
    assert validate_request(request(root, share, protected=names), UID).protected == tuple(names)
    assert "directly inside a folder" in refused(request(root, share, protected=["a/b"]))
    assert validate_request(request(root, share, protected=[]), UID).protected == ()
    assert "list" in refused(request(root, share, protected=".git"))
    assert "list" in refused(request(root, share, protected=None))
    assert "list" in refused(request(root, share, protected=["n"] * 65))
    for bad in ("a/b", ".vscode/tasks.json", "/.git", "..", ".", "", 7):
        assert "directly inside" in refused(request(root, share, protected=[".git", bad]))
    assert "twice" in refused(request(root, share, protected=[".git", ".git"]))


def test_caller_ids():
    assert caller_ids({"PKEXEC_UID": str(UID)})[0] == UID
    assert caller_ids({"SUDO_UID": str(UID)})[0] == UID
    with pytest.raises(RequestError):
        caller_ids({})


def test_open_nofollow_refuses_links_anywhere(tmp_path):
    (tmp_path / "real" / "inner").mkdir(parents=True)
    os.symlink(tmp_path / "real", tmp_path / "link")
    fd = open_nofollow(str(tmp_path / "real" / "inner"))
    os.close(fd)
    for path in (tmp_path / "link", tmp_path / "link" / "inner"):
        with pytest.raises(OSError):
            open_nofollow(str(path))


def test_remount_flags_keep_the_other_options():
    entry = MountEntry("/x", ("rw", "nosuid", "nodev", "relatime"))
    assert remount_flags(entry, True) == (
        MS_REMOUNT | MS_BIND | MS_RDONLY | MS_NOSUID | MS_NODEV | MS_RELATIME
    )
    assert remount_flags(MountEntry("/x", ("ro",)), False) == MS_REMOUNT | MS_BIND | MS_STRICTATIME


def test_exposure_ranks():
    git = (".git",)
    both = (".envrc", ".git")
    assert exposure(FolderState("a", HIDDEN)) == 0
    assert exposure(FolderState("a", READ)) == 1
    assert exposure(FolderState("a", WRITE, git, git)) == 2
    assert exposure(FolderState("a", WRITE, both, git)) == 2
    assert exposure(FolderState("a", WRITE, git, both)) == 3
    assert exposure(FolderState("a", WRITE, (), git)) == 3
    assert exposure(FolderState("a", WRITE)) == 2
    assert exposure(FolderState("a", CONFLICT)) == 4
    assert _desired_exposure(WRITE, git) == 2 and _desired_exposure(WRITE, ()) == 3


def test_main_refuses_without_root(monkeypatch, capsys):
    if os.geteuid() == 0:
        pytest.skip("running as root")
    assert helper.main() == 2
    assert "root" in capsys.readouterr().out
