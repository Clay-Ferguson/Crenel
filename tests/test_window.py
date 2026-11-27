"""The window end to end, with a fake helper runner in place of pkexec."""

from __future__ import annotations

import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox
from windowchrome import WindowFrame

from crenel import window as window_module
from crenel.config import load_settings
from crenel.protocol import HelperReply
from crenel.shares import (
    CONFLICT,
    FILE,
    HIDDEN,
    READ,
    UNLISTED,
    WRITE,
    Change,
    FolderState,
)
from crenel.style import READ_ROW_HUE, WRITE_ROW_HUE, row_tint

from conftest import ok_results

WIDTH = len(window_module.HEADERS)


def listed_state(name, mode, *args, **kwargs):
    """A FolderState for an item on the list (one with a path)."""
    kwargs.setdefault("path", f"/somewhere/{name}")
    return FolderState(name, mode, *args, **kwargs)


def change(name, mode, kind="folder", path=None):
    """A change as the request carries it."""
    return {"name": name, "path": path, "mode": mode, "kind": kind}



def test_lists_the_items_all_hidden(window, projects):
    root, share = projects
    assert window.names() == ["ABC", "DEF", "ghi", "AGENTS.md"]
    assert all(window.state(n).mode == HIDDEN for n in window.names())
    assert window.state("ABC").path == os.path.join(root, "ABC")
    assert window.radio("ABC", HIDDEN).isChecked()
    assert os.path.isdir(share)  # created on the first refresh
    assert "3 folders · 1 file · 0 shared" in window.status_text()
    assert not window.apply_button.isEnabled()
    assert share in window.paths_label.text()
    row = window.names().index("ABC")
    assert window.table.item(row, window_module.COL_LOCATION).text() == root
    assert not window.table.item(row, window_module.COL_DELETE).icon().isNull()


def test_clicking_marks_a_change(window):
    window.radio("ABC", WRITE).click()
    assert window.desired("ABC") == WRITE
    assert [c.name for c in window.marked()] == ["ABC"]
    assert window.apply_button.isEnabled()
    assert "1 change not applied yet" in window.status_text()
    window.radio("ABC", HIDDEN).click()
    assert window.marked() == []


def row_backgrounds(window, name):
    """Each cell's background color in `name`'s row, None where there is none."""
    row = window.names().index(name)
    colors = []
    for column in range(window.table.columnCount()):
        brush = window.table.item(row, column).data(Qt.ItemDataRole.BackgroundRole)
        colors.append(brush.color().name() if brush is not None else None)
    return colors


def test_read_and_write_rows_are_tinted_whole(window):
    read, write = row_tint(READ_ROW_HUE).name(), row_tint(WRITE_ROW_HUE).name()
    assert read != write
    assert row_backgrounds(window, "ABC") == [None] * WIDTH  # Hidden keeps the stripes
    window.radio("ABC", WRITE).click()
    assert row_backgrounds(window, "ABC") == [write] * WIDTH
    window.radio("ABC", READ).click()
    assert row_backgrounds(window, "ABC") == [read] * WIDTH
    window.radio("AGENTS.md", READ).click()  # a file row, its empty Write cell too
    assert row_backgrounds(window, "AGENTS.md") == [read] * WIDTH
    window.hide_all()
    assert row_backgrounds(window, "ABC") == [None] * WIDTH


def test_a_conflict_row_is_not_tinted(window, monkeypatch):
    states = {"ABC": listed_state("ABC", CONFLICT, detail="mounted from elsewhere")}
    monkeypatch.setattr(window_module, "read_states", lambda root, share, protected: states)
    window.refresh(ask=False)
    assert row_backgrounds(window, "ABC") == [None] * WIDTH


def test_apply_sends_one_request_and_refreshes(window, runner):
    window.choose("ABC", WRITE)
    window.choose("DEF", READ)
    runner.replies.append(ok_results)
    window.apply()
    assert len(runner.requests) == 1
    changes = runner.requests[0]["changes"]
    root = os.path.dirname(window.state("ABC").path)
    assert changes == [
        change("ABC", "write", path=root + "/ABC"),
        change("DEF", "read", path=root + "/DEF"),
    ]
    assert runner.requests[0]["force"] is False
    # The fake changed nothing, so the refresh shows the real state again.
    assert window.marked() == []


def test_controls_are_locked_while_applying(window, runner):
    runner.hold = True
    window.choose("ABC", READ)
    window.apply()
    assert not window.apply_button.isEnabled() and not window.refresh_button.isEnabled()
    window.choose("DEF", WRITE)  # ignored while the helper runs
    assert window.desired("DEF") == HIDDEN
    runner.finish()
    assert window.refresh_button.isEnabled()


def test_a_cancelled_password_keeps_the_changes_marked(window, runner, dialogs):
    window.choose("ABC", READ)
    runner.replies.append(HelperReply(error="The password prompt was cancelled."))
    window.apply()
    assert "cancelled" in dialogs[-1][1]
    assert [c.name for c in window.marked()] == ["ABC"]


def test_busy_folders_offer_a_forced_retry(window, runner, dialogs):
    window.choose("DEF", HIDDEN)
    window.choose("ABC", READ)

    def busy(request):
        return HelperReply(results=({"name": "ABC", "mode": "read", "ok": False,
                                     "busy": True, "error": "in use", "warning": ""},))

    runner.replies.extend([busy, ok_results])
    dialogs.answer = QMessageBox.StandardButton.Yes
    window.apply()
    # Only busy folders: no summary, straight to the question. The forced
    # retry then gets its own summary.
    assert [title for title, _ in dialogs] == ["Crenel — in use", "Crenel — Applied"]
    assert "in use" in dialogs[0][1]
    assert len(runner.requests) == 2
    assert runner.requests[1]["force"] is True
    assert runner.requests[1]["changes"] == [change("ABC", "read", path=window.state("ABC").path)]


def applied_states(monkeypatch, states):
    """Make the refresh after Apply see `states`, as if the helper had made them."""
    monkeypatch.setattr(window_module, "read_states", lambda root, share, protected: states)


def test_a_successful_apply_is_confirmed(window, runner, dialogs, monkeypatch):
    window.choose("ABC", WRITE)
    window.choose("DEF", READ)
    git = (".git",)
    applied_states(monkeypatch, {
        "ABC": listed_state("ABC", WRITE, git, git),
        "DEF": listed_state("DEF", READ),
        "ghi": listed_state("ghi", HIDDEN),
    })
    runner.replies.append(ok_results)
    window.apply()
    title, text = dialogs[-1]
    assert title == "Crenel — Applied"
    assert text.startswith("All 2 changes were applied.")
    assert "✓  ABC: now writable, protected: .git" in text
    assert "✓  DEF: now read-only" in text
    assert "Last Apply: All 2 changes were applied." in window.status_text()


def test_one_change_reads_naturally(window, runner, dialogs, monkeypatch):
    window.choose("DEF", READ)
    applied_states(monkeypatch, {"DEF": listed_state("DEF", READ)})
    runner.replies.append(ok_results)
    window.apply()
    assert dialogs[-1][1].startswith("The change was applied.")


def test_a_partial_apply_is_a_warning(window, runner, dialogs):
    window.choose("ABC", READ)
    window.choose("DEF", READ)
    runner.replies.append(HelperReply(results=(
        {"name": "ABC", "mode": "read", "ok": True, "busy": False, "error": "", "warning": ""},
        {"name": "DEF", "mode": "read", "ok": False, "busy": False,
         "error": "Permission denied", "warning": ""},
    )))
    window.apply()
    title, text = dialogs[-1]
    assert title == "Crenel — Apply"
    assert text.startswith("1 of 2 changes applied.")
    assert "✗  DEF: Permission denied" in text


def test_a_refresh_clears_the_last_result(window, runner, monkeypatch):
    window.choose("DEF", READ)
    applied_states(monkeypatch, {"DEF": listed_state("DEF", READ)})
    runner.replies.append(ok_results)
    window.apply()
    assert "Last Apply" in window.status_text()
    window.refresh()
    assert "Last Apply" not in window.status_text()


def test_busy_without_retry_stays_marked(window, runner, dialogs):
    window.choose("ABC", READ)
    runner.replies.append(lambda r: HelperReply(results=(
        {"name": "ABC", "mode": "read", "ok": False, "busy": True, "error": "", "warning": ""},)))
    window.apply()
    assert len(runner.requests) == 1
    assert [c.name for c in window.marked()] == ["ABC"]


def test_failures_are_reported(window, runner, dialogs):
    window.choose("ABC", READ)
    runner.replies.append(HelperReply(results=(
        {"name": "ABC", "mode": "read", "ok": False, "busy": False,
         "error": "mount --bind: Permission denied", "warning": ""},)))
    window.apply()
    assert "ABC: mount --bind: Permission denied" in dialogs[-1][1]


def test_hide_all(window, monkeypatch, projects):
    states = {
        "ABC": listed_state("ABC", WRITE, (".git",), (".git",)),
        "DEF": listed_state("DEF", READ),
    }
    monkeypatch.setattr(window_module, "read_states", lambda root, share, protected: states)
    window.refresh(ask=False)
    assert "2 shared (1 writable, 1 read-only)" in window.status_text()
    window.hide_all()
    assert [c.name for c in window.marked()] == ["ABC", "DEF"]
    assert not window.hide_all_button.isEnabled()


def test_refresh_asks_before_dropping_changes(window, dialogs):
    window.choose("ABC", READ)
    assert window.refresh() is False  # the fixture answers No
    assert window.marked()
    dialogs.answer = QMessageBox.StandardButton.Yes
    assert window.refresh() is True
    assert window.marked() == []


def test_a_conflict_row(window, monkeypatch):
    states = {"ABC": listed_state("ABC", CONFLICT, detail="mounted from elsewhere")}
    monkeypatch.setattr(window_module, "read_states", lambda root, share, protected: states)
    window.refresh(ask=False)
    assert window.desired("ABC") is None
    assert not any(window.radio("ABC", m).isChecked() for m in (HIDDEN, READ, WRITE))
    assert "1 in conflict" in window.status_text()
    window.choose("ABC", HIDDEN)
    assert window.marked()  # choosing anything replaces what is there


def test_the_protected_names_mark_write_folders(window, monkeypatch, conf):
    def read_states(_root, _share, protected):
        found = tuple(n for n in (".envrc", ".git") if n in protected)
        return {"ABC": listed_state("ABC", WRITE, (".git",), found)}

    monkeypatch.setattr(window_module, "read_states", read_states)
    window.refresh(ask=False)
    assert window.marked() == []
    assert "(read-only: .git)" in window.table.item(window._rows["ABC"], 0).toolTip()
    conf(protected=(".git", ".envrc"))
    window.refresh(ask=False)
    assert [c.name for c in window.marked()] == ["ABC"]  # .envrc is missing
    conf(protected=(".git", "# .envrc"))
    window.refresh(ask=False)
    assert window.marked() == []  # a commented name is not wanted
    conf(protected=())
    window.refresh(ask=False)
    assert [c.name for c in window.marked()] == ["ABC"]  # .git is no longer wanted


def test_the_window_is_framed_with_the_menu_bar_below_the_title_bar(qtbot, window):
    frame = window.findChild(WindowFrame)
    assert frame is not None and len(frame.title_bar.buttons) == 3  # minimize, maximize, close
    window.show()
    qtbot.waitExposed(window)
    assert window.menuBar().geometry().top() >= frame.title_bar.geometry().bottom()


def test_show_commands(window):
    assert window.commands_text() == "Nothing to apply."
    window.choose("DEF", READ)
    text = window.commands_text()
    assert "# DEF: hidden → read-only" in text
    assert "mount -o remount,bind,ro" in text


def test_the_commands_dialog_is_framed_with_a_close_button_only(window):
    window.choose("DEF", READ)
    window.show_commands()
    dialog = window._commands_dialog
    assert dialog is not None
    frame = dialog.findChild(WindowFrame)
    assert frame is not None and frame.title_bar.buttons == [frame.title_bar.close_button]
    # The title bar is inside the window, so the dialog is taller by it.
    assert dialog.height() == 420 + frame.title_bar.height()
    dialog.close()


def test_missing_settings_are_reported_not_listed(qtbot, conf, runner):
    conf(share_dir="")
    win = window_module.MainWindow(runner=runner)
    qtbot.addWidget(win)
    assert win.names() == []
    assert "No share folder" in win.status_text()
    assert win.needs_setup()


def test_an_empty_list_says_how_to_add(qtbot, conf, runner):
    conf(items=())
    win = window_module.MainWindow(runner=runner)
    qtbot.addWidget(win)
    assert win.names() == []
    assert window_module.EMPTY_TEXT in win.status_text()
    assert not win.needs_setup()


def test_close_waits_for_apply(window, runner):
    runner.hold = True
    window.choose("ABC", READ)
    window.apply()
    assert window.close() is False
    runner.finish()
    assert window.close() is True


def test_stray_items_block_sharing_but_not_hiding(window, runner, dialogs, monkeypatch, projects):
    _root, share = projects
    with open(os.path.join(share, "notes.txt"), "w") as handle:
        handle.write("x")
    states = {"ABC": listed_state("ABC", WRITE), "DEF": listed_state("DEF", HIDDEN)}
    monkeypatch.setattr(window_module, "read_states", lambda root, share, protected: states)
    window.refresh(ask=False)
    assert "⚠ 1 stray item in the share folder" in window.status_text()
    window.choose("DEF", READ)
    window.apply()
    assert runner.requests == []
    title, text = dialogs[-1]
    assert title == "Crenel — share folder not empty" and "notes.txt" in text
    window.choose("DEF", HIDDEN)
    window.choose("ABC", HIDDEN)
    window.apply()
    assert [c["name"] for c in runner.requests[-1]["changes"]] == ["ABC"]



# -- files -------------------------------------------------------------------------------


AGENTS = "/somewhere/AGENTS.md"


def file_state(mode, current=True):
    return listed_state("AGENTS.md", mode, kind=FILE, current=current, path=AGENTS)


def files_shared(monkeypatch, file):
    """Make every refresh see the listed folders plus AGENTS.md as `file`."""
    real = window_module.read_states

    def read_states(root, share, protected):
        states = real(root, share, protected)
        states["AGENTS.md"] = file
        return states

    monkeypatch.setattr(window_module, "read_states", read_states)


def test_files_are_rows_after_the_folders_without_write(window):
    assert window.state("AGENTS.md").kind == FILE
    assert window.radio("AGENTS.md", HIDDEN).isChecked()
    assert window.radio("AGENTS.md", READ) is not None
    assert window.radio("AGENTS.md", WRITE) is None
    row = window.names().index("AGENTS.md")
    assert window.table.cellWidget(row, window_module.MODE_COLUMNS[WRITE]) is None
    assert window.radio("ABC", WRITE) is not None
    assert not window.table.item(row, window_module.COL_NAME).icon().isNull()
    assert window.table.horizontalHeaderItem(window_module.COL_NAME).text() == "Name"


def test_sharing_a_file(window, runner):
    path = window.state("AGENTS.md").path
    window.radio("AGENTS.md", READ).click()
    assert window.marked() == [Change("AGENTS.md", READ, FILE, path)]
    assert "# file AGENTS.md: hidden → read-only" in window.commands_text()
    runner.replies.append(ok_results)
    window.apply()
    assert runner.requests[0]["changes"] == [change("AGENTS.md", "read", "file", path)]


def test_an_out_of_date_file_is_a_pending_change(window, monkeypatch):
    files_shared(monkeypatch, file_state(READ, current=False))
    window.refresh(ask=False)
    assert window.marked() == [Change("AGENTS.md", READ, FILE, AGENTS)]
    assert "out of date" in window.table.item(3, window_module.COL_NAME).toolTip()
    assert "# file AGENTS.md: out of date → read-only" in window.commands_text()


def test_hide_all_hides_the_files_too(window, monkeypatch, runner):
    files_shared(monkeypatch, file_state(READ))
    window.refresh(ask=False)
    assert "1 file · 1 shared (0 writable, 1 read-only)" in window.status_text()
    assert window.marked() == []
    window.choose("DEF", READ)
    window.hide_all()
    assert window.marked() == [Change("AGENTS.md", HIDDEN, FILE, AGENTS)]
    runner.replies.append(ok_results)
    window.apply()
    assert runner.requests[0]["changes"] == [change("AGENTS.md", "hidden", "file", AGENTS)]


def test_a_file_s_summary_line(window, runner, dialogs, monkeypatch):
    window.choose("AGENTS.md", READ)
    files_shared(monkeypatch, file_state(READ))
    runner.replies.append(ok_results)
    window.apply()
    title, text = dialogs[-1]
    assert title == "Crenel — Applied" and "✓  AGENTS.md: now read-only" in text


# -- adding and removing items ---------------------------------------------------------


def elsewhere(projects, name):
    root, _share = projects
    return os.path.join(os.path.dirname(root), "elsewhere", name)


def test_add_a_folder_and_a_file_from_anywhere(window, projects, monkeypatch, dialogs):
    folder, file = elsewhere(projects, "xyz"), elsewhere(projects, "readme.txt")
    monkeypatch.setattr(
        window_module.QFileDialog, "getExistingDirectory", lambda *args: folder
    )
    monkeypatch.setattr(
        window_module.QFileDialog, "getOpenFileNames", lambda *args: ([file], "")
    )
    window.choose("ABC", READ)
    window.add_folder()
    window.add_file()
    assert dialogs == []
    assert window.names() == ["ABC", "DEF", "ghi", "xyz", "AGENTS.md", "readme.txt"]
    assert window.state("xyz").path == folder and window.state("readme.txt").kind == FILE
    assert window.state("xyz").mode == HIDDEN
    assert window.radio("readme.txt", WRITE) is None  # any file, read-only
    assert [c.name for c in window.marked()] == ["ABC"]  # the mark survives
    assert load_settings()[0].items[-2:] == (folder, file)


def test_several_files_at_once(window, projects, monkeypatch, dialogs):
    root, _share = projects
    picked = [
        elsewhere(projects, "readme.txt"),
        os.path.join(root, "notes.txt"),
        os.path.join(root, "AGENTS.md"),          # already on the list
        os.path.join(root, "link-to-DEF"),        # a symlink
    ]
    monkeypatch.setattr(
        window_module.QFileDialog, "getOpenFileNames", lambda *args: (picked, "")
    )
    window.add_file()
    assert window.names()[-3:] == ["AGENTS.md", "notes.txt", "readme.txt"]
    title, text = dialogs[-1]
    assert title == "Crenel — Add" and text.startswith("2 items added. Not added:")
    assert "already on the list" in text and "symlink" in text
    assert load_settings()[0].items[-2:] == tuple(picked[:2])


def test_two_picks_with_the_same_name_add_only_the_first(window, projects, dialogs):
    root, _share = projects
    first, second = os.path.join(root, "notes.txt"), os.path.join(root, "ABC", "notes.txt")
    with open(second, "w") as handle:
        handle.write("x")
    assert window.add_paths([first, second]) == 1
    assert window.state("notes.txt").path == first
    assert "named notes.txt is already" in dialogs[-1][1]


def test_nothing_added_saves_nothing(window, projects, dialogs):
    before = load_settings()[0].items
    assert window.add_paths([elsewhere(projects, "ABC")]) == 0
    assert not dialogs[-1][1].startswith("0 items")
    assert load_settings()[0].items == before


def test_a_cancelled_picker_adds_nothing(window, monkeypatch):
    monkeypatch.setattr(window_module.QFileDialog, "getExistingDirectory", lambda *args: "")
    monkeypatch.setattr(window_module.QFileDialog, "getOpenFileNames", lambda *args: ([], ""))
    window.add_folder()
    window.add_file()
    assert window.names() == ["ABC", "DEF", "ghi", "AGENTS.md"]


def test_add_refuses_a_second_item_with_the_same_name(window, projects, dialogs):
    assert window.add_path(elsewhere(projects, "ABC")) is False
    assert "named ABC is already" in dialogs[-1][1]
    assert window.names() == ["ABC", "DEF", "ghi", "AGENTS.md"]


def test_add_refuses_a_symlink(window, projects, dialogs):
    root, _share = projects
    assert window.add_path(os.path.join(root, "link-to-DEF")) is False
    assert "symlink" in dialogs[-1][1]


def test_remove_a_hidden_item(window, projects):
    root, _share = projects
    window.choose("DEF", READ)
    row = window.names().index("ABC")
    window.table.cellClicked.emit(row, window_module.COL_DELETE)
    assert window.names() == ["DEF", "ghi", "AGENTS.md"]
    assert [c.name for c in window.marked()] == ["DEF"]
    assert os.path.join(root, "ABC") not in load_settings()[0].items
    assert os.path.isdir(os.path.join(root, "ABC"))  # the folder itself is untouched


def test_clicking_another_column_removes_nothing(window):
    window.table.cellClicked.emit(0, window_module.COL_NAME)
    assert len(window.names()) == 4


def test_a_shared_item_cannot_be_removed(window, monkeypatch, dialogs):
    states = {"ABC": listed_state("ABC", READ), "DEF": listed_state("DEF", HIDDEN)}
    monkeypatch.setattr(window_module, "read_states", lambda items, share, protected: states)
    window.refresh(ask=False)
    assert window.remove_item("ABC") is False
    assert "Set it to Hidden and press Apply first" in dialogs[-1][1]
    assert len(load_settings()[0].items) == 4


def test_a_row_not_on_the_list_can_only_be_hidden(window, monkeypatch, runner):
    states = {"old": FolderState("old", CONFLICT, detail=UNLISTED)}
    monkeypatch.setattr(window_module, "read_states", lambda items, share, protected: states)
    window.refresh(ask=False)
    assert window.radio("old", HIDDEN) is not None
    assert window.radio("old", READ) is None and window.radio("old", WRITE) is None
    row = window.names().index("old")
    assert window.table.item(row, window_module.COL_DELETE).icon().isNull()
    assert window.table.item(row, window_module.COL_LOCATION).text() == "(not on the list)"
    assert window.remove_item("old") is False
    window.hide_all()
    runner.replies.append(ok_results)
    window.apply()
    assert runner.requests[0]["changes"] == [change("old", "hidden")]


def test_a_missing_item_can_only_be_hidden(window, monkeypatch):
    states = {"gone": listed_state("gone", HIDDEN, exists=False)}
    monkeypatch.setattr(window_module, "read_states", lambda items, share, protected: states)
    window.refresh(ask=False)
    assert window.radio("gone", HIDDEN).isEnabled()
    assert not window.radio("gone", READ).isEnabled()
    assert not window.radio("gone", WRITE).isEnabled()
    row = window.names().index("gone")
    assert window.table.item(row, window_module.COL_LOCATION).text().endswith("(not found)")
