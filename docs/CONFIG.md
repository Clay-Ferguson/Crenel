# Crenel configuration file

Crenel keeps its settings in `~/.config/crenel/crenel-config.yaml`. It is created on the first run, and rewritten whenever you press **Save** in Options ▸ Settings, or add or remove an item in the window. Comments and blank lines you add yourself do not survive a save, but keys Crenel does not know about do.

```yaml
folders:
  share_dir: "~/vm-share"

protection:
  protected:
    - ".git"

sharing:
  items:
    - "/home/you/projects/ABC"
    - "/mnt/data/XYZ"
    - "/home/you/projects/AGENTS.md"
```

## Keys

- `folders.share_dir`: the folder the VM's virtiofs share points at (see the [User Guide](USER_GUIDE.md#one-time-vm-setup)). `~` is expanded, and a symlinked path is resolved to the real folder. Defaults to `~/vm-share`, and is created if missing. It must not be inside an item on the list, or contain one, and must hold nothing but empty folders, empty files and Crenel's own shares.
- `protection.protected`: a list of folder or file names directly inside each project, made read-only inside the VM for projects shared Write. Defaults to `[".git"]`; `[]` protects nothing. An item starting with `#` is a comment, kept but ignored (the settings dialog shows it as a commented line). A name with a `/` in it (a path), `.` or `..` is dropped. See [Protected names](USER_GUIDE.md#protected-names).
- `sharing.items`: the folders and files the window lists, one absolute path each, in the order they were added (the window sorts them). Empty on first run. Each is shared under its last component, so no two may end in the same name; the window's **Add ▾** checks that, and a later duplicate in a hand-edited file is ignored. A path that is not absolute and normalized (`~`, `..`, a trailing `/`) is dropped. See [Adding and removing items](USER_GUIDE.md#adding-and-removing-items).

An older Crenel had a `folders.projects_root` key instead of a list. It is no longer used, but is kept like any other unknown key; add the items you want with **Add ▾**.

A key holding the wrong type is ignored and its default used instead. A file that cannot be parsed at all gives the defaults, and the settings dialog says so before you save over it.

## No commands

There are deliberately no command templates in this file. The commands that mount and unmount folders run as root, and this file can be written by anything running as you. Letting it decide what root runs would turn a compromised user account into a compromised machine. The operations are fixed in Crenel's helper, and **Show Commands** in the main window shows exactly what they will be.
