"""The config file: what it holds, how it is read, and how it is written.

One YAML file at `CONFIG_PATH` holds the share folder the VM's virtiofs
share points at and the protected names, the folders or files inside each
folder shared Write that are made read-only (`.git` by default), which the
settings dialog edits, and the items: the folders and files the window
lists, which its Add menu and delete icons edit.

Every key is described once, in `KEYS`, and loading and rendering are driven
from that table. Adding a setting is a `Settings` field, a `KEYS` row and a
widget in the dialog. This is DupFinder's design, trimmed.

There are deliberately **no commands** in here. Everything that runs as root
is fixed in `helper.py`, so a config file (which anything running as you can
write) can never decide what root does.

Loading is forgiving: a missing file, malformed YAML, or a key of the wrong
type falls back to the defaults. Saving rewrites the whole file through a
temp file and `os.replace`.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, fields, replace
from typing import Any

from .shares import item_kind, item_name, overlaps, valid_name

try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on how the app was started
    YAML_AVAILABLE = False


CONFIG_PATH = os.path.expanduser("~/.config/crenel/crenel-config.yaml")

# The share folder offered on first run: visible in the home folder, so it is
# obvious what the VM is pointed at. The list of items starts out empty.
DEFAULT_SHARE_DIR = "~/vm-share"
DEFAULT_PROTECTED = (".git",)

# A protected-names line starting with this is a comment: kept, but ignored.
# (So a name really starting with "#" cannot be protected.)
COMMENT = "#"


@dataclass(frozen=True)
class Settings:
    """The config file as a record."""

    share_dir: str = DEFAULT_SHARE_DIR
    # The protected-names lines as written, comments included. See
    # `protected_names` for the ones in use.
    protected: tuple[str, ...] = DEFAULT_PROTECTED
    # The folders and files the window lists: absolute, normalized paths,
    # each shared under its last component, so no two end in the same name.
    items: tuple[str, ...] = ()

    @property
    def protected_names(self) -> tuple[str, ...]:
        """The protected names in use: `protected` without its comment lines."""
        return tuple(line for line in self.protected if not is_comment(line))

    @property
    def share_path(self) -> str:
        """The share folder as a real absolute path, or "" if unset."""
        return real_path(self.share_dir) if self.share_dir else ""


def is_comment(line: str) -> bool:
    return line.startswith(COMMENT)


def real_path(path: str) -> str:
    """`path` with "~" expanded, made absolute, and with symlinks resolved.

    The helper refuses any path that goes through a symlink, and mountinfo
    reports real paths, so this is the form every comparison uses.
    """
    return os.path.realpath(os.path.expanduser(path.strip()))


DEFAULTS = Settings()

FILE_COMMENT = """\
# Crenel configuration.
#
# Crenel rewrites this file when you press Save in the settings dialog, which
# reformats it: your own comments and blank lines here will not survive.
"""

SHARE_COMMENT = """\
  # The folder the VM's virtiofs share points at. Crenel mounts each item
  # you share into it, so it must be empty apart from what Crenel puts there.
  # It must not be inside any item on the list, or contain one.
"""

PROTECTED_COMMENT = """\
  # Folders or files directly inside each project shared Write that are made
  # read-only inside the VM, one name per item ([] for none). The usual one
  # is .git, so an agent cannot plant a hook (or a .git of its own) that runs
  # on the host the next time you use git there. Names only, never paths.
  # An item starting with "#" is a comment, kept but ignored.
"""

ITEMS_COMMENT = """\
  # The folders and files Crenel lists, one absolute path each (the window's
  # Add menu and delete icons edit this). Each is shared under its own name,
  # so no two may end in the same name. A file is only ever shared read-only.
"""

STRING = "string"
LIST = "list"
PATHS = "paths"


@dataclass(frozen=True)
class Key:
    field: str
    section: str
    name: str
    kind: str
    comment: str


KEYS = (
    Key("share_dir", "folders", "share_dir", STRING, SHARE_COMMENT),
    Key("protected", "protection", "protected", LIST, PROTECTED_COMMENT),
    Key("items", "sharing", "items", PATHS, ITEMS_COMMENT),
)

SECTIONS = ("folders", "protection", "sharing")

assert sorted(key.field for key in KEYS) == sorted(f.name for f in fields(Settings))


# -- writing ----------------------------------------------------------------


def _quote(value: str) -> str:
    """`value` as a YAML double-quoted scalar."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _section(mapping: Any) -> dict:
    return mapping if isinstance(mapping, dict) else {}


def _indent_yaml(mapping: dict, indent: str) -> str:
    """Keys this version does not know, carried through a rewrite."""
    if not mapping or not YAML_AVAILABLE:
        return ""
    dumped = yaml.safe_dump(mapping, sort_keys=False, default_flow_style=False, allow_unicode=True)
    return "".join(f"{indent}{line}\n" for line in dumped.splitlines())


def _render_key(key: Key, value: Any) -> str:
    if key.kind in (LIST, PATHS):
        if not value:
            return f"{key.comment}  {key.name}: []\n"
        items = "".join(f"    - {_quote(item)}\n" for item in value)
        return f"{key.comment}  {key.name}:\n{items}"
    return f"{key.comment}  {key.name}: {_quote(value)}\n"


def render_config(settings: Settings, config: dict | None = None) -> str:
    """The full text of a config file holding `settings`, keeping unknown keys."""
    config = _section(config)
    text = FILE_COMMENT
    for section in SECTIONS:
        keys = [key for key in KEYS if key.section == section]
        known = {key.name for key in keys}
        text += f"\n{section}:\n"
        text += "\n".join(_render_key(key, getattr(settings, key.field)) for key in keys)
        extra = {k: v for k, v in _section(config.get(section)).items() if k not in known}
        text += _indent_yaml(extra, "  ")
    extra_top = {k: v for k, v in config.items() if k not in SECTIONS}
    return text + _indent_yaml(extra_top, "")


def ensure_config() -> None:
    """Create `CONFIG_PATH` with the defaults if it isn't there yet."""
    if os.path.exists(CONFIG_PATH):
        return
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
            handle.write(render_config(DEFAULTS))
    except OSError as exc:
        print(f"Crenel: could not create {CONFIG_PATH}: {exc}")


# -- reading ----------------------------------------------------------------


def read_config() -> tuple[dict, str | None]:
    """The parsed config, plus a message if it could not be read."""
    if not YAML_AVAILABLE:
        return {}, "PyYAML is not available, so the config file was not read."
    try:
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
    except FileNotFoundError:
        return {}, None
    except (OSError, yaml.YAMLError) as exc:
        print(f"Crenel: error loading {CONFIG_PATH}: {exc}")
        return {}, str(exc)
    if loaded is None:
        return {}, None
    if not isinstance(loaded, dict):
        return {}, "The config file does not contain a YAML mapping."
    return loaded, None


def _read_key(config: dict, key: Key, default: Any) -> Any:
    value = _section(config.get(key.section)).get(key.name)
    if key.kind == LIST:
        # Items that are neither plain names nor comments are dropped one by one.
        if not isinstance(value, list):
            return default
        lines = (item.strip() for item in value if isinstance(item, str))
        kept = (line for line in lines if is_comment(line) or valid_name(line))
        return tuple(dict.fromkeys(kept))
    if key.kind == PATHS:
        # Paths that are not absolute and normalized are dropped one by one.
        if not isinstance(value, list):
            return default
        paths = (item.strip() for item in value if isinstance(item, str))
        return tuple(dict.fromkeys(path for path in paths if is_item_path(path)))
    if not isinstance(value, str):
        return default
    return value.strip()


def load_settings() -> tuple[Settings, str | None]:
    """The file as a `Settings`, plus a message if it could not be read.

    Every field falls back to its default on its own, so one bad key costs
    only that key.
    """
    config, error = read_config()
    fallback = Settings()
    values = {key.field: _read_key(config, key, getattr(fallback, key.field)) for key in KEYS}
    return Settings(**values), error


def save_settings(settings: Settings) -> str | None:
    """Write `settings` to `CONFIG_PATH`; return an error message or None."""
    config, _error = read_config()
    text = render_config(settings, config)
    temporary = f"{CONFIG_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, CONFIG_PATH)
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return f"Could not write {CONFIG_PATH}:\n\n{exc}"
    return None


def is_item_path(path: str) -> bool:
    """Whether `path` is a form the list keeps: absolute, normalized, not "/"."""
    return (
        os.path.isabs(path)
        and os.path.normpath(path) == path
        and not path.startswith("//")
        and valid_name(item_name(path))
    )


def folder_problems(settings: Settings) -> list[str]:
    """Why `settings` cannot be used to list and share items; [] if it can.

    A share folder that does not exist yet is not a problem: Crenel creates
    it (see `ensure_share_dir`). The helper checks all of this again, as root.
    """
    problems = []
    share = settings.share_path
    if not share:
        problems.append("No share folder is set. Choose one under Options ▸ Settings.")
    elif os.path.exists(share) and not os.path.isdir(share):
        problems.append(f"The share folder is not a folder:\n{share}")
    if share:
        for path in settings.items:
            if overlaps(path, share):
                problems.append(
                    f"The share folder must not be inside, or contain, a listed item:\n{path}"
                )
    return problems


def resolve_item(path: str) -> str:
    """`path` as the list stores it: the folders above it resolved, the last part kept.

    A symlink as the last part is kept as a symlink, for `add_problems` to
    refuse: sharing it would share whatever it points to, under its name.
    """
    path = os.path.expanduser(path.strip())
    parent, name = os.path.split(os.path.abspath(path).rstrip("/") or "/")
    return os.path.join(os.path.realpath(parent), name) if name else "/"


def add_problems(path: str, settings: Settings) -> list[str]:
    """Why `path` (as `resolve_item` gives it) cannot be added to the list; [] if it can."""
    name = item_name(path)
    if not valid_name(name):
        return [f"{path} cannot be shared: it has no name of its own."]
    try:
        info = os.lstat(path)
    except OSError as exc:
        return [f"{path} cannot be used: {exc.strerror or exc}."]
    if os.path.islink(path):
        return [f"{path} is a symlink. Add the folder or file it points to instead."]
    if item_kind(path) is None:
        return [f"{path} is not a folder or a regular file."]
    if info.st_uid != os.getuid():
        return [f"{path} is not owned by you, so Crenel will not share it."]
    if path in settings.items:
        return [f"{path} is already on the list."]
    for other in settings.items:
        if item_name(other) == name:
            return [
                f"Something named {name} is already on the list:\n{other}\n\n"
                "The VM sees each item under its own name, so two cannot have the same one."
            ]
    share = settings.share_path
    if share and overlaps(path, share):
        return [f"{path} is the share folder, is inside it, or contains it."]
    return []


def with_item(settings: Settings, path: str) -> Settings:
    """`settings` with `path` added to the list."""
    return replace(settings, items=tuple(dict.fromkeys((*settings.items, path))))


def without_item(settings: Settings, path: str) -> Settings:
    """`settings` with `path` taken off the list."""
    return replace(settings, items=tuple(p for p in settings.items if p != path))


def protected_problems(names: Iterable[str]) -> list[str]:
    """Why each of `names` cannot be a protected name; [] if all of them can.

    Comment lines are never a problem.
    """
    problems = []
    for name in names:
        if is_comment(name) or valid_name(name):
            continue
        if "/" in name:
            problems.append(
                f"{name} is a path. A protected name must be directly inside each "
                "folder, like .vscode: anything deeper could be got around by "
                "renaming the folder above it."
            )
        elif name in (".", ".."):
            problems.append(f"{name} is not a name that can be protected.")
        else:
            problems.append(f"{name[:40]}… is too long to be a file or folder name.")
    return problems


def ensure_share_dir(settings: Settings) -> str | None:
    """Create the share folder if it is missing. An error message, or None."""
    share = settings.share_path
    if not share or os.path.isdir(share):
        return None
    try:
        os.makedirs(share, mode=0o755, exist_ok=True)
    except OSError as exc:
        return f"Could not create the share folder {share}:\n{exc.strerror or exc}"
    return None
