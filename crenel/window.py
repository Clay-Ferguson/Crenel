"""The window: one row per listed folder or file, with Hidden / Read / Write beside each.

The rows are the folders on the user's list (`Settings.items`), then the
files, which can only be Hidden or Read, each sorted by name. Add ▾ puts a
folder or a file on the list (the native picker), and a row's delete icon
takes it off, once it is Hidden. Something mounted in the share folder that
is not on the list still gets a row, which can only be hidden. Each row's radio
buttons start out showing what the VM can see right now, read from the
kernel's mount table at startup and on every Refresh. Clicking a radio
button only *marks* a change: the row turns amber and bold, and nothing
happens until Apply. Apply sends every marked change to the root helper in
one request, so there is one password prompt however many folders change.

A row in conflict (something mounted in its place that Crenel would not have
put there) shows a ⚠ and no radio button. Choosing any mode for it makes
Apply replace whatever is there.

A shared file that has been replaced on the host (saved by writing a new
file and renaming it) is still the old file in the VM. Its row shows as a
pending change, and Apply shares the new one.

Below the list:
- Add ▾ adds a folder or a file to the list.
- Refresh re-reads the mounts (and asks before discarding marked changes).
- Show Commands previews what Apply will do, as shell commands.
- Hide All marks every row Hidden.
- Apply carries the changes out.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QAction, QBrush, QColor, QIcon, QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFileIconProvider,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QRadioButton,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from windowchrome import (
    apply_frame,
    apply_menus,
    apply_radios,
    apply_scrollbars,
    close_markdown_windows,
)

from . import APP_NAME, messages
from .config import (
    Settings,
    add_problems,
    ensure_share_dir,
    folder_problems,
    load_settings,
    resolve_item,
    save_settings,
    with_item,
    without_item,
)
from .help import show_user_guide
from .privilege import HelperRunner
from .protocol import HelperReply, build_request
from .settings import show_settings, stray_text
from .shares import (
    CONFLICT,
    FILE,
    FILE_MODES,
    HIDDEN,
    MODES,
    READ,
    UNLISTED,
    WRITE,
    Change,
    FolderState,
    needs_change,
    plan_changes,
    read_mountinfo,
    read_states,
    render_step,
    stage_setup_commands,
    stage_teardown_commands,
    stray_entries,
)
from .statusbar import BusyStatusBar
from .style import (
    CONFLICT_FG,
    CONTROL_BAR_PADDING,
    DANGER_BUTTON_BG,
    PENDING_FG,
    PRIMARY_BUTTON_BG,
    READ_ROW_HUE,
    SCROLLBAR_HANDLE,
    SECONDARY_BUTTON_BG,
    WRITE_ROW_HUE,
    action_button,
    mono_font,
    row_tint,
    table_style,
)

COL_NAME = 0
COL_LOCATION = 1
MODE_COLUMNS = {HIDDEN: 2, READ: 3, WRITE: 4}
COL_DELETE = 5
HEADERS = ("Name", "Location", "Hidden", "Read", "Write", "")
MODE_IDS = {mode: index for index, mode in enumerate(MODES)}

# Room for a 22px radio indicator plus the item padding, and for the header text.
RADIO_COLUMN_WIDTH = 110
DELETE_COLUMN_WIDTH = 48
ROW_HEIGHT = 44

CONFLICT_MARK = "⚠ "

# The hue a row is tinted with while its radio buttons say Read or Write.
ROW_HUES = {READ: READ_ROW_HUE, WRITE: WRITE_ROW_HUE}

MODE_TIPS = {
    HIDDEN: "The VM cannot see it at all",
    READ: "The VM can read it but not change it",
    WRITE: "The VM can read and change it (folders only)",
}

MODE_WORDS = {
    HIDDEN: "hidden",
    READ: "read-only",
    WRITE: "writable",
    CONFLICT: "in conflict",
}

APPLY_TIP = "Make the marked changes (asks for your password once)"
REFRESH_TIP = "Read what is shared right now, dropping changes not yet applied"
COMMANDS_TIP = "Show what Apply will do, as the equivalent shell commands"
HIDE_ALL_TIP = "Mark every folder and file Hidden (press Apply to carry it out)"
ADD_TIP = "Put a folder, or one or more files, on the list (they start out Hidden)"
DELETE_TIP = "Take {name} off the list (only once it is Hidden; the {kind} itself is untouched)"
EMPTY_TEXT = "Nothing listed yet: press Add to choose a folder or a file"


def printable(text: str) -> str:
    """`text` with undecodable filename bytes shown as U+FFFD (labels only)."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


class CommandsDialog(QDialog):
    """A read-only, monospaced view of the commands Apply would run."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} — Commands")
        frame = apply_frame(self)
        self.resize(900, 420 + frame.title_bar.height())
        layout = QVBoxLayout(self)
        self.view = QPlainTextEdit(text)
        self.view.setReadOnly(True)
        self.view.setFont(mono_font())
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        apply_scrollbars(self.view, handle=SCROLLBAR_HANDLE)
        layout.addWidget(self.view, 1)
        close = action_button("Close", SECONDARY_BUTTON_BG, uniform=True)
        close.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close)
        layout.addLayout(row)


class MainWindow(QMainWindow):
    def __init__(self, runner: HelperRunner | None = None) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        frame = apply_frame(self)
        self.resize(980, 640 + frame.title_bar.height())

        # The runner is a parameter so tests can hand in a fake one: the real
        # one starts pkexec.
        self.runner = runner if runner is not None else HelperRunner(self)
        self.runner.finished.connect(self._on_reply)

        self._settings = Settings()
        # What the mounts say, what each row's radio buttons say (None: no
        # choice yet, a conflict row), and the request being applied.
        self._states: dict[str, FolderState] = {}
        self._desired: dict[str, str | None] = {}
        self._groups: dict[str, QButtonGroup] = {}
        self._rows: dict[str, int] = {}
        self._applying: dict[str, Change] = {}
        # What is in the share folder that Crenel did not put there.
        self._stray: list[str] = []
        # The headline of the last Apply's summary, shown in the status bar
        # until the next Apply or a Refresh you ask for.
        self._last_result = ""
        self._problem = ""
        self._commands_dialog: CommandsDialog | None = None

        self._build_menus()

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        self.paths_label = QLabel()
        self.paths_label.setWordWrap(True)
        self.paths_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.paths_label)

        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setStyleSheet(table_style())
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        # One line per cell, a long Location cut in the middle, so its end
        # (the "(not found)" note) always shows.
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_LOCATION, QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        for mode, column in MODE_COLUMNS.items():
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(column, RADIO_COLUMN_WIDTH)
            self.table.horizontalHeaderItem(column).setToolTip(MODE_TIPS[mode])
        header.setSectionResizeMode(COL_DELETE, QHeaderView.ResizeMode.Fixed)
        header.resizeSection(COL_DELETE, DELETE_COLUMN_WIDTH)
        for column in (COL_NAME, COL_LOCATION):
            self.table.horizontalHeaderItem(column).setTextAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
        self.table.horizontalHeaderItem(COL_LOCATION).setToolTip("The folder it is in")
        self.table.cellClicked.connect(self._on_cell_clicked)
        apply_scrollbars(self.table, handle=SCROLLBAR_HANDLE)
        layout.addWidget(self.table, 1)
        self._delete_icon = QIcon.fromTheme(
            "user-trash", self.style().standardIcon(QStyle.StandardPixmap.SP_TrashIcon)
        )

        self.add_folder_action = QAction("&Folder…", self)
        self.add_folder_action.setStatusTip("Put a folder on the list")
        self.add_folder_action.triggered.connect(self.add_folder)
        self.add_file_action = QAction("F&iles…", self)
        self.add_file_action.setStatusTip("Put one or more files on the list (shared read-only)")
        self.add_file_action.triggered.connect(self.add_file)
        self.add_menu = QMenu(self)
        self.add_menu.addAction(self.add_folder_action)
        self.add_menu.addAction(self.add_file_action)
        apply_menus(self.add_menu)

        self.refresh_button = action_button("Refresh", SECONDARY_BUTTON_BG, CONTROL_BAR_PADDING)
        self.refresh_button.setToolTip(REFRESH_TIP)
        self.refresh_button.clicked.connect(lambda: self.refresh())
        self.commands_button = action_button(
            "Show Commands", SECONDARY_BUTTON_BG, CONTROL_BAR_PADDING
        )
        self.commands_button.setToolTip(COMMANDS_TIP)
        self.commands_button.clicked.connect(self.show_commands)
        self.hide_all_button = action_button("Hide All", DANGER_BUTTON_BG, CONTROL_BAR_PADDING)
        self.hide_all_button.setToolTip(HIDE_ALL_TIP)
        self.hide_all_button.clicked.connect(self.hide_all)
        self.apply_button = action_button("Apply", PRIMARY_BUTTON_BG, CONTROL_BAR_PADDING)
        self.apply_button.setToolTip(APPLY_TIP)
        self.apply_button.clicked.connect(self.apply)

        self.add_button = action_button("Add ▾", SECONDARY_BUTTON_BG, CONTROL_BAR_PADDING)
        self.add_button.setToolTip(ADD_TIP)
        self.add_button.clicked.connect(self._show_add_menu)

        control_bar = QHBoxLayout()
        control_bar.addWidget(self.add_button)
        control_bar.addWidget(self.refresh_button)
        control_bar.addWidget(self.commands_button)
        control_bar.addWidget(self.hide_all_button)
        control_bar.addStretch(1)
        control_bar.addWidget(self.apply_button)
        layout.addLayout(control_bar)

        self._status = BusyStatusBar()
        self.setStatusBar(self._status)

        self.refresh(ask=False)

    # -- menus --------------------------------------------------------------

    def _build_menus(self) -> None:
        bar = self.menuBar()
        apply_menus(bar)

        file_menu = bar.addMenu("&File")
        add_folder = QAction("&Add Folder…", self)
        add_folder.setStatusTip("Put a folder on the list")
        add_folder.triggered.connect(self.add_folder)
        file_menu.addAction(add_folder)
        add_file = QAction("Add F&iles…", self)
        add_file.setStatusTip("Put one or more files on the list (shared read-only)")
        add_file.triggered.connect(self.add_file)
        file_menu.addAction(add_file)
        self._menu_add_actions = (add_folder, add_file)
        file_menu.addSeparator()
        refresh_action = QAction("&Refresh", self)
        refresh_action.setShortcut(QKeySequence.StandardKey.Refresh)
        refresh_action.setStatusTip("Read what is shared right now")
        refresh_action.triggered.connect(lambda: self.refresh())
        file_menu.addAction(refresh_action)
        exit_action = QAction("E&xit", self)
        exit_action.setStatusTip(f"Close {APP_NAME}")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        options = bar.addMenu("&Options")
        self.settings_action = QAction("&Settings", self)
        self.settings_action.setStatusTip("The share folder and the protected names")
        self.settings_action.triggered.connect(self.open_settings)
        options.addAction(self.settings_action)
        guide_action = QAction("&User Guide", self)
        guide_action.setStatusTip(f"Everything {APP_NAME} does, and the one-time VM setup")
        guide_action.triggered.connect(lambda: show_user_guide(self))
        options.addAction(guide_action)

    # -- reading the state -------------------------------------------------------

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def problem(self) -> str:
        """Why nothing is listed (settings missing or wrong), or ""."""
        return self._problem

    def refresh(self, ask: bool = True, keep: dict[str, str] | None = None) -> bool:
        """Re-read the settings and the mounts, and rebuild the list.

        With `ask`, marked changes are only thrown away after a Yes. `keep`
        re-marks some choices on top of the fresh state: after an Apply,
        the folders that were busy or not authorized stay marked, so
        pressing Apply again retries them. Returns False if nothing was done.
        """
        if self.runner.running:
            return False
        marked = self.marked()
        if ask and marked:
            answer = messages.question(
                self,
                f"{APP_NAME} — Refresh",
                f"Discard {plural(len(marked), 'change')} not yet applied?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
        if ask:
            # A Refresh you asked for shows the state from now on, not news
            # of the last Apply.
            self._last_result = ""

        settings, _error = load_settings()
        self._settings = settings
        problems = folder_problems(settings)
        if not problems:
            share_error = ensure_share_dir(settings)
            if share_error:
                problems = [share_error]
        states: dict[str, FolderState] = {}
        stray: list[str] = []
        if not problems:
            try:
                states = read_states(
                    settings.items, settings.share_path, settings.protected_names
                )
                stray = stray_entries(settings.share_path, read_mountinfo())
            except OSError as exc:
                problems = [f"Could not read the mount table: {exc.strerror or exc}"]
                states = {}
        self._problem = problems[0] if problems else ""
        self._states = states
        self._stray = stray
        self._show_paths()
        self._desired = {n: (s.mode if s.mode != CONFLICT else None) for n, s in states.items()}
        for name, mode in (keep or {}).items():
            if name in self._desired:
                self._desired[name] = mode
        self._rebuild()
        self._update()
        return True

    def _show_paths(self) -> None:
        share = self._settings.share_path or "(not set)"
        self.paths_label.setText(f"VM share: {share}")

    # -- the list -------------------------------------------------------------------

    def _rebuild(self) -> None:
        self.table.setRowCount(0)
        for group in self._groups.values():
            group.deleteLater()
        self._groups.clear()
        self._rows.clear()
        self.table.setRowCount(len(self._states))
        icons = QFileIconProvider()
        folder_icon = icons.icon(QFileIconProvider.IconType.Folder)
        file_icon = icons.icon(QFileIconProvider.IconType.File)
        for row, (name, state) in enumerate(self._states.items()):
            is_file = state.kind == FILE
            item = QTableWidgetItem(printable(name))
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setIcon(file_icon if is_file else folder_icon)
            self.table.setItem(row, COL_NAME, item)
            location = QTableWidgetItem(self._location_text(state))
            location.setFlags(Qt.ItemFlag.ItemIsEnabled)
            location.setToolTip(printable(state.path) if state.path else UNLISTED)
            self.table.setItem(row, COL_LOCATION, location)
            # A blank item under each radio cell (a file row's empty Write
            # cell too), so the row's tint covers all of it.
            for column in MODE_COLUMNS.values():
                blank = QTableWidgetItem()
                blank.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self.table.setItem(row, column, blank)
            delete = QTableWidgetItem()
            delete.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if state.path:
                delete.setIcon(self._delete_icon)
                delete.setToolTip(
                    DELETE_TIP.format(name=printable(name), kind="file" if is_file else "folder")
                )
            self.table.setItem(row, COL_DELETE, delete)
            group = QButtonGroup(self)
            if not state.path:
                modes = (HIDDEN,)  # not on the list: Crenel can only take it down
            else:
                modes = FILE_MODES if is_file else MODES
            for mode in modes:
                radio = QRadioButton()
                radio.setToolTip(MODE_TIPS[mode])
                radio.setAccessibleName(f"{printable(name)}: {mode}")
                # An item that is gone can still be hidden, and nothing else.
                radio.setEnabled(mode == HIDDEN or state.exists)
                apply_radios(radio)
                group.addButton(radio, MODE_IDS[mode])
                cell = QWidget()
                cell_layout = QHBoxLayout(cell)
                cell_layout.setContentsMargins(0, 0, 0, 0)
                cell_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
                cell_layout.addWidget(radio)
                self.table.setCellWidget(row, MODE_COLUMNS[mode], cell)
            group.idClicked.connect(lambda mode_id, n=name: self.choose(n, MODES[mode_id]))
            self._groups[name] = group
            self._rows[name] = row
            self._sync_radios(name)
            self._paint(name)

    @staticmethod
    def _location_text(state: FolderState) -> str:
        if not state.path:
            return "(not on the list)"
        parent = printable(os.path.dirname(state.path))
        return parent if state.exists else f"{parent} (not found)"

    def radio(self, name: str, mode: str) -> QRadioButton | None:
        """The radio button for `name` in `mode`, None if the row has none (for tests)."""
        button = self._groups[name].button(MODE_IDS[mode])
        assert button is None or isinstance(button, QRadioButton)
        return button

    def names(self) -> list[str]:
        return list(self._states)

    def state(self, name: str) -> FolderState:
        return self._states[name]

    def desired(self, name: str) -> str | None:
        return self._desired[name]

    def _sync_radios(self, name: str) -> None:
        group = self._groups[name]
        desired = self._desired[name]
        if desired is None:
            # An exclusive group refuses to uncheck its last checked button.
            group.setExclusive(False)
            for button in group.buttons():
                button.setChecked(False)
            group.setExclusive(True)
        else:
            button = group.button(MODE_IDS[desired])
            if button is not None:
                button.setChecked(True)

    def _paint(self, name: str) -> None:
        """The row: amber and bold if marked, ⚠ if in conflict, tinted for Read/Write."""
        row = self._rows[name]
        item = self.table.item(row, COL_NAME)
        if item is None:
            return
        hue = ROW_HUES.get(self._desired[name] or "")
        background = QBrush(row_tint(hue)) if hue is not None else None
        for column in range(self.table.columnCount()):
            cell = self.table.item(row, column)
            if cell is not None:
                cell.setData(Qt.ItemDataRole.BackgroundRole, background)
        state = self._states[name]
        pending = self.is_pending(name)
        prefix = CONFLICT_MARK if state.mode == CONFLICT else ""
        item.setText(prefix + printable(name))
        font = item.font()
        font.setBold(pending)
        item.setFont(font)
        if pending:
            item.setForeground(QBrush(QColor(PENDING_FG)))
        elif state.mode == CONFLICT:
            item.setForeground(QBrush(QColor(CONFLICT_FG)))
        else:
            item.setData(Qt.ItemDataRole.ForegroundRole, None)
        if state.path:
            tip = printable(state.path)
            if not state.exists:
                tip += "\n(not found, or no longer a plain folder or file)"
        else:
            tip = "Not on the list"
        tip += f"\nNow: {MODE_WORDS[state.mode]}"
        if state.mode != HIDDEN and not state.current:
            tip += " (out of date: the file was replaced on the host)"
        if state.protections:
            tip += f" (read-only: {', '.join(map(printable, state.protections))})"
        if state.detail:
            tip += f"\n{state.detail}"
        desired = self._desired[name]
        if pending and desired is not None:
            tip += f"\nAfter Apply: {MODE_WORDS[desired]}"
        item.setToolTip(tip)

    # -- choosing ---------------------------------------------------------------

    def is_pending(self, name: str) -> bool:
        desired = self._desired.get(name)
        if desired is None:
            return False
        return needs_change(self._states[name], desired)

    def marked(self) -> list[Change]:
        """The changes Apply would make, in list order."""
        return [
            Change(name, mode, self._states[name].kind, self._states[name].path)
            for name, mode in self._desired.items()
            if mode is not None and self.is_pending(name)
        ]

    def choose(self, name: str, mode: str) -> None:
        """Mark `name` to become `mode` (what a radio button click does)."""
        if self.runner.running:
            self._sync_radios(name)
            return
        self._desired[name] = mode
        self._sync_radios(name)
        self._paint(name)
        self._update()

    def _pending_marks(self, leaving_out: str = "") -> dict[str, str]:
        """The marked changes as {name: mode}, to carry across a re-read of the list."""
        return {c.name: c.mode for c in self.marked() if c.name != leaving_out}

    # -- the list of items --------------------------------------------------------

    def _show_add_menu(self) -> None:
        self.add_menu.exec(self.add_button.mapToGlobal(QPoint(0, self.add_button.height())))

    def add_folder(self) -> None:
        """Pick a folder with the native picker and put it on the list."""
        if self.runner.running:
            return
        chosen = QFileDialog.getExistingDirectory(
            self, f"{APP_NAME} — Add a folder", os.path.expanduser("~")
        )
        if chosen:
            self.add_path(chosen)

    def add_file(self) -> None:
        """Pick one or more files with the native picker and put them on the list.

        GNOME's picker selects several files with Ctrl or Shift. Folders
        are one at a time: Qt asks a native picker for several only in its
        file mode.
        """
        if self.runner.running:
            return
        chosen, _filter = QFileDialog.getOpenFileNames(
            self, f"{APP_NAME} — Add files", os.path.expanduser("~")
        )
        if chosen:
            self.add_paths(chosen)

    def add_path(self, path: str) -> bool:
        """Put `path` on the list (it starts out Hidden). False if refused."""
        return self.add_paths([path]) == 1

    def add_paths(self, paths: Iterable[str]) -> int:
        """Put each of `paths` on the list (Hidden), and say why any were refused.

        Each is checked against the list as it stands with the ones before
        it added, so two picks with the same name cannot both go on. Returns
        how many were added.
        """
        if self.runner.running:
            return 0
        settings = self._editable_settings("Add")
        if settings is None:
            return 0
        added = 0
        refused: list[str] = []
        for path in paths:
            resolved = resolve_item(path)
            problems = add_problems(resolved, settings)
            if problems:
                refused.extend(problems)
                continue
            settings = with_item(settings, resolved)
            added += 1
        if added:
            error = save_settings(settings)
            if error:
                messages.warning(self, f"{APP_NAME} — Add", error)
                return 0
            self.refresh(ask=False, keep=self._pending_marks())
        if refused:
            text = "\n\n".join(refused)
            if added:
                text = f"{plural(added, 'item')} added. Not added:\n\n{text}"
            messages.warning(self, f"{APP_NAME} — Add", text)
        return added

    def remove_item(self, name: str) -> bool:
        """Take `name` off the list, if the VM cannot see it. False if refused."""
        if self.runner.running or name not in self._states:
            return False
        state = self._states[name]
        if not state.path:
            return False
        if state.mode != HIDDEN:
            messages.warning(
                self,
                f"{APP_NAME} — Remove",
                f"{printable(name)} is {MODE_WORDS[state.mode]} in the VM right now. "
                "Set it to Hidden and press Apply first, then take it off the list.",
            )
            return False
        settings = self._editable_settings("Remove")
        if settings is None:
            return False
        error = save_settings(without_item(settings, state.path))
        if error:
            messages.warning(self, f"{APP_NAME} — Remove", error)
            return False
        self.refresh(ask=False, keep=self._pending_marks(leaving_out=name))
        return True

    def _editable_settings(self, action: str) -> Settings | None:
        """The config as it is on disk, or None (after saying why) if it cannot be read.

        Saving over a config that could not be read would replace the whole
        list with just this one change.
        """
        settings, error = load_settings()
        if error:
            messages.warning(
                self,
                f"{APP_NAME} — {action}",
                f"The config file could not be read, so the list was not changed:\n\n{error}",
            )
            return None
        return settings

    def _on_cell_clicked(self, row: int, column: int) -> None:
        names = self.names()
        if column == COL_DELETE and 0 <= row < len(names):
            self.remove_item(names[row])

    def hide_all(self) -> None:
        for name in self._desired:
            self._desired[name] = HIDDEN
            self._sync_radios(name)
            self._paint(name)
        self._update()

    # -- status --------------------------------------------------------------------

    def status_text(self) -> str:
        if self._problem:
            return self._problem
        modes = [s.mode for s in self._states.values()]
        read, write, conflicts = modes.count(READ), modes.count(WRITE), modes.count(CONFLICT)
        files = sum(1 for s in self._states.values() if s.kind == FILE)
        if modes:
            text = plural(len(modes) - files, "folder")
            if files:
                text += f" · {plural(files, 'file')}"
            text += f" · {read + write} shared ({write} writable, {read} read-only)"
        else:
            text = EMPTY_TEXT
        if conflicts:
            text += f" · {conflicts} in conflict"
        if self._stray:
            text += f" · ⚠ {plural(len(self._stray), 'stray item')} in the share folder"
        pending = len(self.marked())
        if pending:
            text += f" · {plural(pending, 'change')} not applied yet"
        if self._last_result:
            text += f" · Last Apply: {self._last_result}"
        return text

    def _update(self) -> None:
        running = self.runner.running
        pending = bool(self.marked())
        self.apply_button.setEnabled(pending and not running)
        self.commands_button.setEnabled(pending and not running)
        self.hide_all_button.setEnabled(
            not running and any(m != HIDDEN for m in self._desired.values())
        )
        self.refresh_button.setEnabled(not running)
        self.add_button.setEnabled(not running)
        for action in (self.add_folder_action, self.add_file_action, *self._menu_add_actions):
            action.setEnabled(not running)
        self.settings_action.setEnabled(not running)
        self.table.setEnabled(not running)
        if not running:
            self._status.set_status(self.status_text())

    # -- show commands ----------------------------------------------------------------

    def commands_text(self) -> str:
        """What Apply will do, folder by folder, as shell commands."""
        changes = self.marked()
        if not changes:
            return "Nothing to apply."
        settings = self._settings
        plans = plan_changes(
            changes,
            settings.share_path,
            settings.protected_names,
            read_mountinfo(),
        )
        lines = [
            "# What Apply will do, as the equivalent commands. Crenel's helper makes",
            "# these as system calls itself, as root, after one password prompt.",
        ]
        staging = any(plan.uses_stage for plan in plans)
        if staging:
            lines.append("")
            lines.append("# A private scratch spot where each share is built before it is")
            lines.append("# moved into the share folder, so the VM only ever sees it finished.")
            lines.extend(stage_setup_commands())
        for plan in plans:
            change = plan.change
            lines.append("")
            state = self._states[change.name]
            before = MODE_WORDS[state.mode] if state.current else "out of date"
            label = printable(change.name)
            if change.kind == FILE:
                label = f"file {label}"
            lines.append(f"# {label}: {before} → {MODE_WORDS[change.mode]}")
            lines.extend(render_step(step) for step in plan.steps)
            if not plan.steps:
                lines.append("# (nothing to do)")
        if staging:
            lines.append("")
            lines.append("# Remove the scratch spot.")
            lines.extend(stage_teardown_commands())
        return "\n".join(lines)

    def show_commands(self) -> None:
        dialog = CommandsDialog(self.commands_text(), self)
        self._commands_dialog = dialog
        dialog.open()

    # -- applying -----------------------------------------------------------------------

    def apply(self) -> None:
        if self.runner.running:
            return
        changes = self.marked()
        if changes:
            self._start(changes, force=False)

    def _start(self, changes: list[Change], force: bool) -> None:
        # Nothing is shared into a share folder holding things Crenel did not
        # put there, since the VM sees those too. Hiding always works.
        if any(c.mode != HIDDEN for c in changes):
            share = self._settings.share_path
            try:
                stray = stray_entries(share, read_mountinfo())
            except OSError:
                stray = []  # the helper reads the table itself and fails on its own
            if stray:
                self._stray = stray
                self._update()
                messages.warning(
                    self,
                    f"{APP_NAME} — share folder not empty",
                    stray_text(share, stray) + "\n\nHiding still works.",
                )
                return
        request = build_request(self._settings, changes, force)
        # Recorded before starting: a runner may reply before start() returns.
        self._applying = {c.name: c for c in changes}
        self._last_result = ""
        error = self.runner.start(request)
        if error:
            self._applying = {}
            messages.warning(self, APP_NAME, error)
            return
        if self.runner.running:
            self._status.set_status(
                f"Applying {plural(len(changes), 'change')} — waiting for authorization…",
                busy=True,
            )
            self._update()

    def apply_summary(self, reply: HelperReply) -> str:
        """The message shown after an Apply: a headline, then one line per folder.

        A folder that worked is described from the state just re-read from the
        mount table (which the helper has also checked), so the summary says
        what the VM can see now, not merely what was asked for.
        """
        results = reply.results
        done = sum(1 for r in results if r.get("ok"))
        if done == len(results):
            headline = (
                "The change was applied." if done == 1
                else f"All {done} changes were applied."
            )
        else:
            headline = f"{done} of {plural(len(results), 'change')} applied."
        lines = []
        for result in results:
            name = result["name"]
            if result.get("ok"):
                now = self._describe(name, result["mode"])
                lines.append(f"✓  {printable(name)}: now {now}")
            elif result.get("busy"):
                lines.append(f"…  {printable(name)}: in use, not changed yet")
            else:
                lines.append(f"✗  {printable(name)}: {result.get('error') or 'failed'}")
        lines += [f"Note: {warning}" for warning in reply.warnings]
        return headline + "\n\n" + "\n".join(lines)

    def _describe(self, name: str, requested: str) -> str:
        """`name`'s current state in words, e.g. "writable, protected: .git"."""
        state = self._states.get(name)
        if state is None:
            # A hidden row that is not on the list drops out of it altogether.
            return MODE_WORDS[requested]
        text = MODE_WORDS[state.mode]
        if state.mode == WRITE and state.protections:
            text += f", protected: {', '.join(map(printable, state.protections))}"
        return text

    def _on_reply(self, reply: HelperReply) -> None:
        requested, self._applying = self._applying, {}
        self._status.set_status("", busy=False)
        if reply.error:
            self.refresh(ask=False, keep={n: c.mode for n, c in requested.items()})
            messages.warning(self, f"{APP_NAME} — Apply", reply.error)
            return
        busy = {name: requested[name] for name in reply.busy if name in requested}
        self.refresh(ask=False, keep={n: c.mode for n, c in busy.items()})
        # A reply that is nothing but busy folders goes straight to the
        # question below; everything else gets a summary first.
        if len(busy) < len(reply.results):
            text = self.apply_summary(reply)
            self._last_result = text.split("\n", 1)[0]
            self._update()
            if reply.failures:
                messages.warning(self, f"{APP_NAME} — Apply", text)
            else:
                messages.information(self, f"{APP_NAME} — Applied", text)
        if busy:
            listed = "\n".join(printable(name) for name in busy)
            answer = messages.question(
                self,
                f"{APP_NAME} — in use",
                f"These are in use, probably by something running in the VM:"
                f"\n\n{listed}\n\nDetach them anyway? They disappear from the VM at once, "
                "but files already open there stay usable until they are closed. To cut "
                "off access completely, stop the agent (or the VM) first.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._start(list(busy.values()), force=True)

    # -- settings ---------------------------------------------------------------------

    def open_settings(self) -> None:
        if self.runner.running:
            return
        if show_settings(self):
            self.refresh(ask=False)

    def needs_setup(self) -> bool:
        """Whether the settings are missing or wrong (checked at startup)."""
        return bool(folder_problems(load_settings()[0]))

    # -- lifecycle ----------------------------------------------------------------------

    def closeEvent(self, event) -> None:
        if self.runner.running:
            # Closing now would orphan pkexec mid-change. Let it finish.
            self._status.set_status("Wait for Apply to finish before closing.", busy=True)
            event.ignore()
            return
        self._status.stop()
        close_markdown_windows()
        super().closeEvent(event)
