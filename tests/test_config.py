"""config.py: reading, writing, and checking the share folder, protected names and items."""

from __future__ import annotations

import os

import yaml

from crenel import config
from crenel.config import (
    Settings,
    add_problems,
    folder_problems,
    load_settings,
    protected_problems,
    resolve_item,
    save_settings,
    with_item,
    without_item,
)

from conftest import listed


def write(text):
    with open(config.CONFIG_PATH, "w") as handle:
        handle.write(text)


def test_round_trip(conf, projects):
    root, share = projects
    settings, error = load_settings()
    assert error is None
    assert settings == Settings(share_dir=share, protected=(".git",), items=listed(root))
    items = ("/a/My App", '/b/a "quoted" \\ name.txt')
    for names in ((), (".git", ".envrc", 'a "quoted" \\ name')):
        assert save_settings(Settings("~/y", names, items)) is None
        assert load_settings()[0] == Settings("~/y", names, items)
    with open(config.CONFIG_PATH) as handle:
        loaded = yaml.safe_load(handle)
    assert loaded["protection"]["protected"] == list(names)
    assert loaded["sharing"]["items"] == list(items)


def test_missing_and_broken_files_fall_back_to_defaults(conf):
    os.unlink(config.CONFIG_PATH)
    assert load_settings() == (Settings(), None)
    with open(config.CONFIG_PATH, "w") as handle:
        handle.write("folders: [broken\n")
    settings, error = load_settings()
    assert settings == Settings() and error


def test_a_wrong_type_costs_only_that_key(conf):
    write(
        'folders:\n  share_dir: "/s"\n'
        'protection:\n  protected: ".envrc"\n'
        'sharing:\n  items: "/a"\n'
    )
    assert load_settings()[0] == Settings(share_dir="/s", protected=(".git",))


def test_items_that_are_not_absolute_normalized_paths_are_dropped(conf):
    write('sharing:\n  items: ["/a/b", "rel/x", "/a/../c", "/", "/a/b/", 3, " /c ", "/a/b"]\n')
    assert load_settings()[0].items == ("/a/b", "/c")


def test_an_old_projects_root_is_carried_through(conf):
    write('folders:\n  projects_root: "/p"\n  share_dir: "/s"\n')
    save_settings(load_settings()[0])
    with open(config.CONFIG_PATH) as handle:
        assert yaml.safe_load(handle)["folders"]["projects_root"] == "/p"


def test_names_that_cannot_be_protected_are_dropped(conf):
    write('protection:\n  protected: [".git", " .envrc ", "a/b", "..", 3, "", ".git"]\n')
    assert load_settings()[0].protected == (".git", ".envrc")


def test_comment_lines_are_kept_but_not_used(conf):
    names = (".git", "# .envrc", "#a/b", ".vscode")
    assert save_settings(Settings("~/y", names)) is None
    settings = load_settings()[0]
    assert settings.protected == names
    assert settings.protected_names == (".git", ".vscode")
    assert protected_problems(settings.protected) == []


def test_protected_problems():
    assert protected_problems([".git", ".envrc", "My Notes"]) == []
    assert "is a path" in protected_problems([".vscode/tasks.json"])[0]
    assert "is a path" in protected_problems(["/.git"])[0]
    assert "can be protected" in protected_problems([".."])[0]
    assert "too long" in protected_problems(["n" * 256])[0]
    assert len(protected_problems(["a/b", ".git", "c/d"])) == 2


def test_unknown_keys_survive_a_save(conf):
    with open(config.CONFIG_PATH, "a") as handle:
        handle.write("future:\n  thing: 3\n")
    save_settings(load_settings()[0])
    with open(config.CONFIG_PATH) as handle:
        assert yaml.safe_load(handle)["future"] == {"thing": 3}


def test_the_file_has_no_commands_in_it():
    text = config.render_config(Settings())
    assert "command" not in text.lower().replace("no commands", "")


def test_folder_problems(projects):
    root, share = projects
    items = listed(root)
    assert folder_problems(Settings(share, items=items)) == []
    assert "No share folder" in folder_problems(Settings(""))[0]
    assert "inside, or contain" in folder_problems(Settings(root + "/ABC/x", items=items))[0]
    assert "inside, or contain" in folder_problems(Settings(root, items=items))[0]
    with open(share, "w") as handle:
        handle.write("x")
    assert "not a folder" in folder_problems(Settings(share))[0]


def test_paths_are_resolved(tmp_path):
    (tmp_path / "real").mkdir()
    os.symlink(tmp_path / "real", tmp_path / "link")
    settings = Settings(share_dir=str(tmp_path / "link"))
    assert settings.share_path == os.path.realpath(tmp_path / "real")
    assert Settings(share_dir="~/s").share_path == os.path.realpath(os.path.expanduser("~/s"))


def test_resolve_item_resolves_the_folders_above_but_not_the_item(tmp_path):
    (tmp_path / "real" / "ABC").mkdir(parents=True)
    os.symlink(tmp_path / "real", tmp_path / "link")
    os.symlink(tmp_path / "real" / "ABC", tmp_path / "real" / "alias")
    real = os.path.realpath(tmp_path / "real")
    assert resolve_item(str(tmp_path / "link" / "ABC")) == real + "/ABC"
    assert resolve_item(str(tmp_path / "link" / "ABC") + "/") == real + "/ABC"
    assert resolve_item(str(tmp_path / "real" / "alias")) == real + "/alias"
    assert resolve_item("/") == "/"


def test_add_problems(projects):
    root, share = projects
    elsewhere = os.path.join(os.path.dirname(root), "elsewhere")
    settings = Settings(share, items=listed(root))
    assert add_problems(elsewhere + "/xyz", settings) == []
    assert add_problems(elsewhere + "/readme.txt", settings) == []  # any file
    assert add_problems(root + "/notes.txt", settings) == []
    assert "already on the list" in add_problems(root + "/ABC", settings)[0]
    assert "named ABC is already" in add_problems(elsewhere + "/ABC", settings)[0]
    assert "symlink" in add_problems(root + "/link-to-DEF", settings)[0]
    assert "cannot be used" in add_problems(root + "/missing", settings)[0]
    assert "no name" in add_problems("/", settings)[0]
    os.makedirs(share + "/inner")
    assert "share folder" in add_problems(share + "/inner", settings)[0]
    assert "share folder" in add_problems(os.path.dirname(share), Settings(share))[0]
    assert "not a folder or a regular file" in add_problems("/dev/null", settings)[0]


def test_with_and_without_an_item():
    settings = Settings(items=("/a", "/b"))
    assert with_item(settings, "/c").items == ("/a", "/b", "/c")
    assert with_item(settings, "/a").items == ("/a", "/b")
    assert without_item(settings, "/a").items == ("/b",)
    assert without_item(settings, "/z") == settings
