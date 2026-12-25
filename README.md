# Multibox Launcher for EDLogistics

A plugin for [EDLogistics](https://github.com/SmokeyRooster/EDLogistics) that adds a **Launcher** tab: start Elite Dangerous and its companion programs for several commanders at once (supports each under its own Windows user). 

![The Launcher tab with two groups of commanders and a list of programs](https://github.com/user-attachments/assets/fe959e91-efa9-4f84-ba81-50a56c7b5185)

## Install

1. You need EDLogistics **2.5.6 or newer**.
2. Download [`MultiboxLauncher.zip`](../../releases/latest/download/MultiboxLauncher.zip) from the [latest release](../../releases/latest).
3. Unpack it into your EDLogistics folder, the one that holds `EDLogistics.exe`. It adds `plugins\MultiboxLauncher\plugin.py`.
4. Start EDLogistics, open **`☰ → Carrier & App Setup → Plugins`** and tick **MultiboxLauncher**.

![The Plugins part of Setup with MultiboxLauncher ticked](https://github.com/user-attachments/assets/3eb4f972-3879-4308-be93-76aadf68df9f)

The plugin keeps itself up to date: when EDLogistics starts, it looks here for a newer release, takes it over and tells you to restart.

## The Launcher tab

- **Commanders & Programs**: Add commanders (display name, **Windows user**, **MinEd profile**, **Raven CMDR**) and programs (**Path**, **Arguments** with `{Commander}`, `{WindowsUser}`, `{MinEdProfile}`), tick the ones to use, drag to reorder, and sort commanders into **groups** (ticking a group ticks exactly its commanders).
- **START SELECTED / Open CMD**: Starts every ticked program (or a command prompt) for every ticked commander under that commander's Windows user. Windows asks for each password once and remembers it; changed or expired passwords are repaired from the launcher.
- **Add to Raven build**: Adds every ticked commander to a Raven Colonial build (`#build=...`) with its own API key from **`☰ → Carrier & App Setup`**.
- **Right-click menu**: On a commander, **Start only this commander** or **Open CMD as this commander**, whatever is ticked; on any entry, Edit and Remove. **Import from Elite Multibox Launcher** is in the same menu: it takes over commanders and programs from the stand-alone launcher's `config.json` (Raven Colonial keys are not taken over; add them in Setup).
- *Note*: The launcher does not create Windows user accounts; make sure every account you enter already exists. For companion programs such as browsers to work properly, log in to each Windows user account at least once and set a default browser there (required for EDMC authentication).

## Licence

GPL v3, like EDLogistics, whose look the tab follows.
