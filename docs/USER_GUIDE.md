# Crenel User Guide

Crenel decides which of your folders (and files) a virtual machine can see. You keep a list of them, from anywhere on your disk, and each one is:

- **Hidden**: the VM cannot see it at all, not even its name.
- **Read**: the VM can read it but cannot change anything in it.
- **Write**: the VM can read and change it (folders only).

It is built for running AI agents in a QEMU/KVM VM: you give the agent the projects you are working on today, and nothing else.

## Contents

- [How it works](#how-it-works)
- [One-time VM setup](#one-time-vm-setup)
- [Using Crenel](#using-crenel)
- [Adding and removing items](#adding-and-removing-items)
- [Protected names](#protected-names)
- [Sharing files](#sharing-files)
- [Folders in use](#folders-in-use)
- [How each share is built](#how-each-share-is-built)
- [The password prompt](#the-password-prompt)
- [Conflicts](#conflicts)
- [Settings](#settings)
- [What Crenel does not protect](#what-crenel-does-not-protect)

## How it works

The VM shares one host folder over virtiofs: the **share folder** (by default `~/vm-share`). That folder starts empty. When you share a folder from your list, Crenel *bind-mounts* it into the share folder, under its own name, wherever it lives on the host:

```
~/projects/ABC   ── mount --bind ──▶   ~/vm-share/ABC   ── virtiofs ──▶   the VM
/mnt/data/XYZ    ── mount --bind ──▶   ~/vm-share/XYZ
```

Because each item keeps its own name in the share folder, no two items on the list can have the same name.

A bind mount makes the same folder appear in a second place. It is not a copy and not a link, so the agent's edits land directly in your real project. Read mode makes that second place read-only. The host's kernel enforces it, so nothing inside the VM, not even root, can write through it.

Hiding an item unmounts it and removes its empty folder (or file) from the share folder.

The VM sees **everything** in the share folder, not only what Crenel shares, and can change whatever is not shared Read. So the share folder must hold nothing but Crenel's shares, empty folders and empty files (an empty folder or file is a share no longer in use, as after a reboot, and shows the VM only its name). Crenel refuses a share folder with anything else in it when you save the settings. If something appears in it later, the status bar shows a **⚠ stray item** count, and Apply refuses to share anything until it is moved out. Hiding still works.

Bind mounts do not survive a reboot, so **everything is Hidden after the host restarts** until you share it again. That is the safe default.

Crenel keeps no record of what is shared: that is read from the kernel's mount table every time. The only thing it keeps is your list of items, in its config file.

## One-time VM setup

Point the VM's virtiofs share at the share folder instead of at your whole projects folder (or wherever it pointed before). With libvirt (virt-manager) and a VM named `ubuntu26.04`:

1. Shut the VM down.
2. Create the share folder (Crenel also creates it on its first run):
   `mkdir -p ~/vm-share`
3. Edit the VM:
   `virsh -c qemu:///system edit ubuntu26.04`
4. In the `<filesystem>` element, change the `<source dir=…>` to the share folder, and keep the `<target dir=…>` tag as it was. The guest's own `/etc/fstab` entry then keeps working unchanged:

```
<filesystem type='mount' accessmode='passthrough'>
  <driver type='virtiofs'/>
  <source dir='/home/you/vm-share'/>
  <target dir='projects'/>
</filesystem>
```

In virt-manager the same field is the shared filesystem's **Source path**.

5. Start the VM. Its shared folder is now empty until you share something from Crenel.

Items you share while the VM is running should appear inside it straight away, because virtiofsd follows new mounts made under the folder it shares. If one does not show up, restart the VM once with it already shared, and tell the developer: it would mean your virtiofsd setup does not pass new mounts through.

## Using Crenel

The window lists the folders on your list, each with a folder icon, sorted by name. Below them come the files, each with a file icon (see [Sharing files](#sharing-files)). The **Location** column shows the folder each one is in. You choose what is on the list (see [Adding and removing items](#adding-and-removing-items)). A folder's row has three radio buttons: **Hidden**, **Read** and **Write**. A file's row has only Hidden and Read. When Crenel starts, and whenever you press **Refresh** (F5), they show what the VM can see right now.

Clicking a radio button only *marks* a change. The item's name turns **amber and bold**, and nothing happens yet. Mark as many as you like, then press **Apply**. Every marked change is made in one go, after one password prompt.

The buttons under the list:

- **Add ▾**: put a folder, or one or more files, on the list (see [Adding and removing items](#adding-and-removing-items)).
- **Refresh**: re-read what is shared. If you have marked changes, Crenel asks before throwing them away.
- **Show Commands**: shows what Apply will do, written as the equivalent `mount` and `umount` commands, folder by folder.
- **Hide All**: marks every folder and file Hidden. Press Apply to carry it out.
- **Apply**: make the marked changes.

Crenel draws its own title bar, in navy, so the window stands out on a dark desktop. It dims while another window has focus. Drag it to move the window, double-click it to maximize or restore, and drag any edge or corner to resize. Dialogs and messages have a close button only. Alt+Space opens GNOME's window menu, for Always on Top and the rest. The folder and file pickers are GNOME's own and keep the system's title bar.

When Apply finishes, a summary says how it went: *All 3 changes were applied.* followed by one line per item with what the VM can see of it now (✓ ABC: now writable, protected: .git). The summary is written from the mount table read back afterwards, not from what was asked for. If anything failed, the summary is a warning instead: it opens with something like *2 of 3 changes applied.* and has a ✗ line saying why for each failure.

The status bar counts the folders and files, how many are shared (writable and read-only), and how many changes are still waiting for Apply. After an Apply it also repeats the summary's first line, until the next Apply or Refresh. Hover over a name to see its full path, its current state and what Apply will change it to.

Changing an already-shared folder, say from Write to Read, takes the share down and puts it back up the new way. A read-only setting changed in place would only reach the host's side and never the VM's (see [How each share is built](#how-each-share-is-built)). So it is briefly unmounted, which needs it not to be in use (see [Folders in use](#folders-in-use)).

## Adding and removing items

The list starts out empty. Press **Add ▾** (or use the File menu) and choose **Folder…** or **Files…**: GNOME's own picker opens, and what you pick is added to the list, Hidden. **Files…** takes several at once (Ctrl- or Shift-click them); folders are added one at a time, since the native folder picker chooses only one. If some of a batch cannot be added, the others are, and one message says which were left out and why. It can be anywhere on your disk, as long as:

- it is a folder or a regular file **you own** (the folders above it can belong to anyone, like `/mnt`);
- it is not a symlink (add what the link points to instead; symlinked folders *above* it are fine, Crenel stores the real path);
- nothing on the list already has the same name, since the VM sees each item under its own name;
- it is not the share folder, inside it, or a folder containing it.

The trash-can icon at the end of a row takes that item off the list. Only a Hidden item can be removed: if the VM can see it, set it to Hidden and press Apply first. Removing an item never touches the folder or file itself, only the list.

An item that has been deleted or moved on the host keeps its row, with *(not found)* in its Location, until you remove it. It can only be set Hidden.

## Protected names

A folder shared Write is writable from inside the VM, all of it. Sometimes you want an agent to be able to change everything in a project *except* a few things. The **protected names** list in Options ▸ Settings is for that: one name per line, `.git` by default.

Every folder or file on the list that is directly inside a folder shared Write is made read-only inside the VM. Crenel mounts each one in its own right, so the VM cannot change, rename, remove or replace it either. The list is one list for every folder, and it applies only to folders shared Write (Read already makes everything read-only).

- A name can be a folder (`.vscode`) or a file (`.envrc`). Everything inside a listed folder is protected.
- Only what a project has when it is shared is protected. If `Makefile` is on the list but a project has none, the agent can create one. Apply the project again after adding the file on the host.
- A symlink is never followed, so a listed name that is a symlink is left alone.
- Names only, never paths: `.vscode`, not `.vscode/tasks.json`. Settings refuses a line with a `/` in it. A deeper path could be got around: the agent would rename the folder above it, which stays writable, and put a new one of its own in its place.
- A line starting with `#` is a comment: it is kept in the list but ignored. Use it to turn a name off for a while without losing it (`# .envrc`), or to leave yourself a note. This means a name that really starts with `#` cannot be protected.

The protection covers only the VM's view. Your own copies on the host stay fully writable.

Changing the list marks every folder currently shared Write that it affects as changed. Press Apply to update them.

### Example: everything except git

Put `.git` on the list (it is there by default) when you want your coding agents to be able to do everything in a project except write to git.

Without it, an agent (or anything that compromised it) could plant a git hook, a script that runs **on the host** the next time you commit there. There are many ways to do that: a file in `.git/hooks`, `core.hooksPath` in `.git/config`, a `.git/commondir` file, a submodule's hooks, or simply renaming `.git` and putting a new one of its own in its place. A read-only `.git` that cannot be renamed or replaced closes all of these at once.

Git in the VM can still read (`git status`, `git log`, `git diff`), but anything that writes to `.git` fails there: commits, branches, fetches, pulls, `git config`. Do those on the host.

A `.git` that is a file (a worktree or a submodule) is protected the same way, so its `gitdir:` line cannot be pointed somewhere else.

### Other names worth listing

Anything in a project that *runs on the host* is worth considering: `.envrc` (direnv runs it when you `cd` in), `.vscode` (its `tasks.json` and settings), `Makefile`, `package.json` (its scripts). The agent can then still read them but not change them.

## Sharing files

Files are on the list too, below the folders. Any regular file you own can be added, but a file is only ever shared **read-only**: its row has only **Hidden** and **Read**, and the VM can read it but not change, rename or delete it.

The usual one is an `AGENTS.md`. Coding agents look for instructions in the folders *above* the project they are working in, such as an `AGENTS.md` that applies to all your projects. The VM sees only the share folder, so a file sitting in your projects folder is normally invisible to it. Add it, set it to **Read** and press Apply, and it is shared beside your folders. Your `~/projects/AGENTS.md` then shows up in the VM one level above each project, where the agent looks:

```
~/projects/AGENTS.md   ── mount --bind, read-only ──▶   ~/vm-share/AGENTS.md
```

Hide All and Apply treat the files just like the folders.

**Edits.** A bind mount shares the file itself, not its name. An edit saved *into* the file shows up in the VM straight away. But many editors save by writing a new file and renaming it over the old one, and then the VM keeps seeing the old text. Press **Refresh** after such a save: the file's row shows as a change waiting for Apply (its tooltip and Show Commands call it *out of date*), and Apply shares the new one.

## Folders in use

A folder cannot be unmounted while something has a file open inside it, for example an agent with a shell sitting in that folder. Crenel then says the folder is in use, keeps your change marked, and asks whether to **detach** it anyway.

Detaching removes it from the VM's view at once. Files that are *already open* in the VM stay usable until they are closed, but nothing new can be opened. To cut access off completely, stop the agent (or shut the VM down) first, then hide it.

This applies to every change to a shared item, not only to hiding it, because every change re-shares it.

## How each share is built

Linux keeps a separate copy of the share folder for the VM, and the kernel copies each new mount into it at the moment the mount arrives. Two things follow from that:

- A share made read-only *after* it arrives would stay writable in the VM's copy.
- A plain bind mount stays *linked* to the project folder it came from. Anything later mounted inside the share, such as a protected name, would be copied back onto your real project, making its `.git` read-only on the host.

So Crenel builds every share off to the side first, in a private, empty scratch spot (`/run/crenel-stage`, which only root can enter and which exists only during an Apply):

1. It mounts the folder there and cuts the link back to the original.
2. It makes the share read-only, or adds the protected names.
3. It moves the finished share into the share folder in one step.

The VM's copy arrives complete, and nothing is ever mounted on your real folder. Nothing is copied either: the scratch spot holds a doorway to the folder, not its files.

## The password prompt

Mounting needs root. Crenel itself never runs as root. Apply hands the list of changes to a small helper program through `pkexec`, which shows your desktop's normal password prompt.

- When Crenel is installed from its `.deb`, the prompt names Crenel, and your password is remembered for a few minutes.
- When Crenel runs from its source folder (`./start.sh`), the prompt names `/usr/bin/python3` and asks every time.

The helper accepts only real paths, each ending in the name it is shared under, and nothing overlapping the share folder. It refuses symlinks and anything not owned by you, and runs no commands and no shell: it makes the mount system calls itself. Commands you could type into a settings field would be a way to run anything as root, so there are none. **Show Commands** shows what the helper will do instead.

If you cancel the prompt, nothing changes and your marked changes stay marked.

## Conflicts

A row marked **⚠** in red has something in its place in the share folder that Crenel did not put there, for example a different folder mounted under an item's name, or several mounts stacked up. None of its radio buttons is selected. Choose any mode and press Apply, and Crenel replaces whatever is there.

Something shared in the share folder whose name is not on your list (one you removed by editing the config file, or one shared by an older Crenel that listed a projects folder) also shows up this way, with *(not on the list)* as its Location. It has only a Hidden button, so it can be taken down.

## Settings

Options ▸ Settings:

- **VM share folder**: the folder the VM's virtiofs share points at. Crenel creates it if it is missing. It must not be inside an item on the list, or contain one, and must hold nothing but empty folders, empty files and Crenel's own shares (see [How it works](#how-it-works)).
- **Read-only in folders shared Write**: the protected names, one per line. See [Protected names](#protected-names).

The list of items is not edited here but in the window (see [Adding and removing items](#adding-and-removing-items)). The settings and the list are kept in a YAML file. See [CONFIG.md](CONFIG.md).

## What Crenel does not protect

- **Folders you share Write.** The agent can change anything in them apart from what is on the [protected names](#protected-names) list. Be careful with anything else in a writable folder that runs on the host: build scripts, `package.json` scripts, a `Makefile`, `.envrc` (direnv), `.vscode/tasks.json`. List the ones you can, review changes before running them on the host, or run them inside the VM.
- **Root in the VM.** libvirt normally runs virtiofsd as root, and passes file ownership straight through, so root inside the VM can create root-owned *setuid* programs in a Write folder, or in the share folder itself (which the VM can always write to). Run on the host, such a program runs as root, not as you. Mounting the filesystems that hold what you share with `nosuid`, or running virtiofsd unprivileged or with an ID map (see libvirt's virtiofs documentation), closes this.
- **Open files after a detach.** See [Folders in use](#folders-in-use).
- **Whatever else the VM shares.** Crenel manages only the share folder. Any other `<filesystem>` in the VM's configuration still shares what it shares.
