"""The helper making real mounts, inside a throwaway user+mount namespace,
set up the way a desktop host is.

`unshare -rm` gives an unprivileged process its own mount table, in which it
is root. The bind mounts made there vanish when it exits and are never
visible to the rest of the system. Inside it the driver:

- marks the root filesystem shared (`mount --make-rshared /`), as systemd
  does on the host. Without this, the mount propagation that matters here
  never happens, and a test can pass on code that fails on a real machine
  (it did once);
- starts a "VM view": a nested mount namespace that is a *slave* of the
  test's, which is exactly how virtiofsd sees the share folder. Writes are
  tried there to see what the VM can really do;
- runs the helper the way pkexec would (`main()`, JSON on stdin, PKEXEC_UID),
  with the scratch spot moved to a folder of the test's own.

It prints what it saw as JSON for these tests to assert on. Skipped where
unprivileged user namespaces are not allowed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# The VM's side: answers "w <path>" with whether it can write there,
# "r <path>" with whether it can rename it (to <path>-old), "l <path>" with
# what is in it, and "c <path>" with the file's text (JSON, null if unreadable).
VM_VIEW = r"""
import sys
for line in sys.stdin:
    kind, path = line.rstrip("\n").split(" ", 1)
    try:
        if kind == "w":
            open(path, "a").close()
        elif kind == "r":
            __import__("os").rename(path, path + "-old")
        elif kind == "l":
            print(" ".join(sorted(__import__("os").listdir(path))), flush=True)
            continue
        elif kind == "c":
            with open(path) as handle:
                print(__import__("json").dumps(handle.read()), flush=True)
            continue
        print("yes", flush=True)
    except OSError:
        print("null" if kind == "c" else "no", flush=True)
"""

DRIVER = r"""
import io, json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from crenel import helper, shares
root, share, base = sys.argv[2], sys.argv[3], sys.argv[4]
script = json.loads(sys.argv[5])
subprocess.run(["mount", "--make-rshared", "/"], check=True)
helper.STAGE_DIR = os.path.join(base, "stage")
os.environ["PKEXEC_UID"] = str(os.getuid())
vm = subprocess.Popen(
    ["unshare", "-m", "--propagation", "slave", sys.executable, "-c", sys.argv[6]],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)
out = []
held = []

def ask_vm(kind, path):
    vm.stdin.write(f"{kind} {path}\n")
    vm.stdin.flush()
    return vm.stdout.readline().strip()

extra = []  # items from outside the projects folder, listed once used

def listed():
    # The window's list: everything in the projects folder, then `extra`.
    names = sorted(n for n in os.listdir(root) if not n.startswith("."))
    return [os.path.join(root, n) for n in names] + extra

def run(changes, force=False, protected=(".git",)):
    # A change is [name, mode, kind?, path?]: the path is <root>/<name> unless given
    # (null for a name not on the list).
    request_changes = []
    for c in changes:
        path = c[3] if len(c) > 3 else os.path.join(root, c[0])
        if path and not path.startswith(root + "/") and path not in extra:
            extra.append(path)
        request_changes.append(
            {"name": c[0], "path": path, "mode": c[1], "kind": c[2] if len(c) > 2 else "folder"}
        )
    request = {"protocol": 4, "share": share, "protected": list(protected),
               "force": force, "changes": request_changes}
    sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(request).encode()))
    buffer = io.StringIO()
    real, sys.stdout = sys.stdout, buffer
    try:
        code = helper.main()
    finally:
        sys.stdout = real
    reply = json.loads(buffer.getvalue())
    rows = shares.read_states(listed(), share, list(protected))
    states = {
        n: [s.mode, list(s.protections)] for n, s in rows.items() if s.kind == shares.FOLDER
    }
    files = {n: [s.mode, s.current] for n, s in rows.items() if s.kind == shares.FILE}
    return {"code": code, "reply": reply, "states": states, "files": files}

def can_write(path):
    try:
        with open(path, "a") as handle:
            handle.write("")
        return True
    except OSError:
        return False

def mounts_on_projects():
    return [e.mount_point for e in shares.read_mountinfo()
            if e.mount_point.startswith(root + "/")]

for op in script:
    kind = op[0]
    if kind == "apply":
        out.append(run(op[1], **op[2]))
    elif kind == "writable":          # through the share, from the host
        out.append(can_write(os.path.join(share, op[1])))
    elif kind == "host":              # the real project, from the host
        out.append(can_write(os.path.join(root, op[1])))
    elif kind == "vm":                # through the share, from the VM's view
        out.append(ask_vm("w", os.path.join(share, op[1])) == "yes")
    elif kind == "vm_rename":
        out.append(ask_vm("r", os.path.join(share, op[1])) == "yes")
    elif kind == "vm_list":
        out.append(ask_vm("l", share).split())
    elif kind == "vm_cat":
        out.append(json.loads(ask_vm("c", os.path.join(share, op[1]))))
    elif kind == "edit":              # rewrite a file in place
        with open(os.path.join(root, op[1]), "w") as handle:
            handle.write(op[2])
        out.append(True)
    elif kind == "replace":           # save it the way many editors do: new file, rename
        temporary = os.path.join(root, ".tmp-" + op[1])
        with open(temporary, "w") as handle:
            handle.write(op[2])
        os.replace(temporary, os.path.join(root, op[1]))
        out.append(True)
    elif kind == "host_mounts":
        out.append(mounts_on_projects())
    elif kind == "hold":
        held.append(os.open(os.path.join(share, op[1]), os.O_RDONLY))
        out.append(True)
    elif kind == "release":
        for fd in held:
            os.close(fd)
        held.clear()
        out.append(True)
    elif kind == "listdir":
        out.append(sorted(os.listdir(share)))
vm.stdin.close()
vm.wait()
print(json.dumps(out))
"""


def _namespaces_work() -> bool:
    if shutil.which("unshare") is None:
        return False
    probe = subprocess.run(["unshare", "-rm", "true"], capture_output=True)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _namespaces_work(), reason="no unprivileged namespaces")


def drive(root, share, script):
    os.makedirs(share, exist_ok=True)
    base = os.path.dirname(share)
    result = subprocess.run(
        ["unshare", "-rm", "--propagation", "unchanged", sys.executable, "-I", "-c", DRIVER,
         str(REPO), root, share, base, json.dumps(script), VM_VIEW],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_read_is_read_only_in_the_vm(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["DEF", "read"]], {}],
        ["vm", "DEF/new-file"],
        ["writable", "DEF/new-file"],
        ["host", "DEF/new-file"],
    ])
    assert out[0]["reply"]["results"][0]["ok"]
    assert out[0]["states"]["DEF"] == ["read", []]
    assert out[1:] == [False, False, True]  # VM no, share no, your own folder yes


def test_write_protects_git_in_the_vm_and_nowhere_else(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["ABC", "write"]], {}],
        ["vm", "ABC/new-file"],
        ["vm", "ABC/.git/config"],
        ["vm", "ABC/.git/hooks/pre-commit"],
        ["vm", "ABC/.git/commondir"],
        ["vm_rename", "ABC/.git"],
        ["host", "ABC/.git/config"],
        ["host", "ABC/.git/hooks/pre-commit"],
        ["host_mounts"],
    ])
    assert out[0]["states"]["ABC"] == ["write", [".git"]]
    # The VM writes the project, but nothing in .git, and cannot swap .git out.
    assert out[1:6] == [True, False, False, False, False]
    assert out[6:8] == [True, True]  # your own .git stays writable
    assert out[8] == []  # nothing mounted on the real project


def test_switching_modes_reaches_the_vm(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["ABC", "write"], ["DEF", "read"]], {}],
        ["apply", [["ABC", "read"], ["DEF", "write"]], {}],
        ["vm", "ABC/x"],
        ["vm", "DEF/x"],
        ["apply", [["ABC", "hidden"], ["DEF", "hidden"]], {}],
        ["vm_list"],
        ["listdir"],
    ])
    assert out[1]["states"]["ABC"] == ["read", []]
    assert out[1]["states"]["DEF"] == ["write", []]
    assert out[2:4] == [False, True]
    assert out[4]["states"]["ABC"][0] == "hidden"
    assert out[5] == [] and out[6] == []  # gone from the VM and the share folder


def test_an_empty_list_protects_nothing(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["ABC", "write"]], {}],
        ["apply", [["ABC", "write"]], {"protected": []}],
        ["vm", "ABC/.git/config"],
    ])
    assert out[1]["states"]["ABC"] == ["write", []]
    assert out[2] is True


def test_every_protected_name_is_read_only_in_the_vm(projects):
    """Folders and files alike, and only what the project has."""
    root, share = projects
    os.mkdir(os.path.join(root, "ABC", ".vscode"))
    for name in (".envrc", ".vscode/tasks.json"):
        with open(os.path.join(root, "ABC", name), "w") as handle:
            handle.write("x\n")
    names = {"protected": [".git", ".envrc", ".vscode", "Makefile"]}
    out = drive(root, share, [
        ["apply", [["ABC", "write"]], names],
        ["vm", "ABC/.envrc"],
        ["vm", "ABC/.vscode/tasks.json"],
        ["vm", "ABC/.git/config"],
        ["vm_rename", "ABC/.envrc"],
        ["vm_rename", "ABC/.vscode"],
        ["vm", "ABC/new-file"],
        ["vm", "ABC/Makefile"],  # not there when shared, so not protected
        ["host", "ABC/.envrc"],
        ["host", "ABC/.vscode/tasks.json"],
        ["host_mounts"],
    ])
    assert out[0]["states"]["ABC"] == ["write", [".envrc", ".git", ".vscode"]]
    assert out[1:8] == [False, False, False, False, False, True, True]
    assert out[8:10] == [True, True]  # your own copies stay writable
    assert out[10] == []


def test_a_name_taken_off_the_list_is_a_change_not_a_conflict(projects):
    root, share = projects
    with open(os.path.join(root, "ABC", ".envrc"), "w") as handle:
        handle.write("x\n")
    out = drive(root, share, [
        ["apply", [["ABC", "write"]], {"protected": [".git", ".envrc"]}],
        ["apply", [], {"protected": [".git"]}],
        ["apply", [["ABC", "write"]], {"protected": [".git"]}],
        ["vm", "ABC/.envrc"],
    ])
    assert out[0]["states"]["ABC"] == ["write", [".envrc", ".git"]]
    assert out[1]["states"]["ABC"] == ["write", [".envrc", ".git"]]
    assert out[2]["reply"]["results"][0]["ok"]
    assert out[2]["states"]["ABC"] == ["write", [".git"]]
    assert out[3] is True


def test_busy_then_forced(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["DEF", "write"]], {}],
        ["hold", "DEF"],
        ["apply", [["DEF", "hidden"]], {}],
        ["apply", [["DEF", "hidden"]], {"force": True}],
        ["release"],
    ])
    busy = out[2]["reply"]["results"][0]
    assert busy["busy"] and not busy["ok"]
    assert out[2]["states"]["DEF"][0] == "write"
    assert out[3]["reply"]["results"][0]["ok"]
    assert out[3]["states"]["DEF"][0] == "hidden"


def test_the_scratch_spot_is_cleaned_up(projects):
    root, share = projects
    drive(root, share, [["apply", [["DEF", "read"]], {}]])
    assert not os.path.exists(os.path.join(os.path.dirname(share), "stage"))


def test_a_symlinked_project_is_refused(projects):
    root, share = projects
    out = drive(root, share, [["apply", [["link-to-DEF", "read"]], {}], ["listdir"]])
    assert out[0]["code"] == 2 and "symlink" in out[0]["reply"]["error"]
    assert out[0]["states"]["link-to-DEF"][0] == "hidden"
    assert out[0]["states"]["DEF"][0] == "hidden"
    assert out[1] == []


def test_a_bad_request_changes_nothing(projects):
    root, share = projects
    out = drive(root, share, [["apply", [["../etc", "read", "folder", "/etc"]], {}], ["listdir"]])
    assert out[0]["code"] == 2 and "folder name" in out[0]["reply"]["error"]
    assert out[1] == []


def test_a_git_file_is_protected_too(projects):
    """A worktree's `.git` file could otherwise be pointed at another gitdir."""
    root, share = projects
    with open(os.path.join(root, "ghi", ".git"), "w") as handle:
        handle.write("gitdir: /elsewhere\n")
    out = drive(root, share, [
        ["apply", [["ghi", "write"]], {}],
        ["vm", "ghi/.git"],
        ["vm_rename", "ghi/.git"],
        ["vm", "ghi/new-file"],
    ])
    assert out[0]["states"]["ghi"] == ["write", [".git"]]
    assert out[1:] == [False, False, True]


def test_an_item_from_another_folder(projects):
    root, share = projects
    elsewhere = os.path.join(os.path.dirname(root), "elsewhere")
    xyz, notes = os.path.join(elsewhere, "xyz"), os.path.join(elsewhere, "readme.txt")
    out = drive(root, share, [
        ["apply", [["xyz", "write", "folder", xyz], ["readme.txt", "read", "file", notes]], {}],
        ["vm", "xyz/new-file"],
        ["vm_cat", "readme.txt"],
        ["vm", "readme.txt"],
        ["vm_list"],
        ["apply", [["xyz", "hidden", "folder", xyz], ["readme.txt", "hidden", "file", notes]], {}],
        ["listdir"],
    ])
    assert all(r["ok"] for r in out[0]["reply"]["results"])
    assert out[0]["states"]["xyz"] == ["write", []]
    assert out[0]["files"]["readme.txt"] == ["read", True]
    assert out[1] is True and os.path.exists(os.path.join(xyz, "new-file"))
    assert out[2] == "plain text\n" and out[3] is False  # any file, but read-only
    assert out[4] == ["readme.txt", "xyz"]
    assert out[5]["states"]["xyz"][0] == "hidden" and out[6] == []


def test_a_name_not_on_the_list_can_be_hidden(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["DEF", "write"]], {}],
        ["apply", [["DEF", "hidden", "folder", None]], {}],
        ["apply", [["DEF", "read", "folder", None]], {}],
        ["listdir"],
    ])
    assert out[1]["reply"]["results"][0]["ok"]
    assert out[1]["states"]["DEF"][0] == "hidden"
    assert out[2]["code"] == 2 and "only be hidden" in out[2]["reply"]["error"]
    assert out[3] == []


def test_an_item_overlapping_the_share_folder_is_refused(projects):
    root, share = projects
    base = os.path.dirname(share)
    out = drive(root, share, [
        ["apply", [[os.path.basename(base), "read", "folder", base]], {}],
        ["listdir"],
    ])
    assert out[0]["code"] == 2 and "contain each other" in out[0]["reply"]["error"]
    assert out[1] == []


# -- files ---------------------------------------------------------------------------

AGENTS = "# Notes to agents\n"  # what conftest's AGENTS.md holds


def test_a_file_is_read_only_in_the_vm(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["AGENTS.md", "read", "file"]], {}],
        ["vm_cat", "AGENTS.md"],
        ["vm", "AGENTS.md"],
        ["vm_rename", "AGENTS.md"],
        ["writable", "AGENTS.md"],
        ["host", "AGENTS.md"],
        ["vm_list"],
        ["host_mounts"],
        ["edit", "AGENTS.md", "edited in place\n"],
        ["vm_cat", "AGENTS.md"],
    ])
    assert out[0]["reply"]["results"][0]["ok"]
    assert out[0]["files"]["AGENTS.md"] == ["read", True]
    assert "AGENTS.md" not in out[0]["states"]  # a file row, not a folder row
    assert out[1] == AGENTS
    assert out[2:6] == [False, False, False, True]  # VM, share: no; your own file: yes
    assert out[6] == ["AGENTS.md"]
    assert out[7] == []  # nothing mounted on the projects folder itself
    assert out[9] == "edited in place\n"  # an edit in place reaches the VM at once


def test_a_replaced_file_is_out_of_date_until_shared_again(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["AGENTS.md", "read", "file"]], {}],
        ["replace", "AGENTS.md", "saved anew\n"],
        ["apply", [], {}],
        ["vm_cat", "AGENTS.md"],
        ["apply", [["AGENTS.md", "read", "file"]], {}],
        ["vm_cat", "AGENTS.md"],
    ])
    assert out[2]["files"]["AGENTS.md"] == ["read", False]
    assert out[3] == AGENTS  # the VM still has the old file
    assert out[4]["reply"]["results"][0]["ok"]
    assert out[4]["files"]["AGENTS.md"] == ["read", True]
    assert out[5] == "saved anew\n"


def test_hiding_a_file_leaves_nothing_behind(projects):
    root, share = projects
    out = drive(root, share, [
        ["apply", [["AGENTS.md", "read", "file"], ["DEF", "read"]], {}],
        ["apply", [["AGENTS.md", "hidden", "file"]], {}],
        ["vm_list"],
        ["listdir"],
    ])
    assert out[1]["reply"]["results"][0]["ok"]
    assert out[1]["files"]["AGENTS.md"] == ["hidden", True]
    assert out[2] == ["DEF"] and out[3] == ["DEF"]


def test_a_file_is_never_writable_and_never_a_link(projects):
    root, share = projects
    os.symlink(os.path.join(root, "AGENTS.md"), os.path.join(root, "LINK.md"))
    out = drive(root, share, [
        ["apply", [["notes.txt", "read", "file"]], {}],
        ["apply", [["AGENTS.md", "write", "file"]], {}],
        ["apply", [["LINK.md", "read", "file"]], {}],
        ["listdir"],
        ["vm", "notes.txt"],
    ])
    assert out[0]["reply"]["results"][0]["ok"]  # any file, not just Markdown
    assert out[1]["code"] == 2 and "only be hidden or read" in out[1]["reply"]["error"]
    assert out[2]["code"] == 2 and "symlink" in out[2]["reply"]["error"]
    assert out[3] == ["notes.txt"]
    assert out[4] is False
