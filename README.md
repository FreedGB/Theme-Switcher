# Theme Switcher

![Theme Switcher](img/theme-switcher.png)

A lightweight GTK4 desktop theme and wallpaper switcher for Ubuntu/GNOME. It provides a floating preview carousel that applies your desktop wallpaper, GNOME GTK theme, icon theme, color scheme and VS Code theme, in a single action.


> [!NOTE]
> The project is inspired by this video : https://www.youtube.com/watch?v=hMtFnb90CDE.

## Demo

<div style="display: flex; width: 100%; justify-content: center;">
    <video style="max-width:900px; height: auto;" src="img/theme-switcher-demo.mp4" controls></video>
</div>

> [!TIP]
> If the video does not appear, you can find it [here](img/theme-switcher-demo.mp4). 



## Project Structure

```text
Theme-Switcher/
├── app.py              # GTK4 coverflow-style UI launcher (GTK glue)
├── switcher_core.py    # GTK-free logic: config, thumbnails/cache, carousel layout, scrolling
├── script.sh           # Applies a theme profile (usable via app.py or CLI)
├── vscode_theme.py     # Comment-safe editor for VS Code's settings.json (used by script.sh)
├── default_profiles.json  # Template copied to ~/.config/theme-switcher/ on first launch
├── style.css           # GTK4 CSS: overlay backdrop, cards, chips, dark and light palettes
├── tests/              # Unit and integration tests (python3 -m unittest discover -s tests -t .)
├── img/                # Screenshot and demo video
├── LICENSE             # MIT License
└── README.md           # Project documentation
```



## Prerequisites

**Requirements:** Python 3.9+ and GTK 4. The interface is developed and checked against GTK 4.14 (Ubuntu 24.04). Older 4.x releases may work with a plainer look; GTK 4.6 (Ubuntu 22.04) is untested.

Install the required system packages on Ubuntu/Debian:

```bash
sudo apt update
sudo apt install -y python3-gi python3-gi-cairo gir1.2-gtk-4.0 python3-pil jq
```

*(Optional)* Install `fzf` if you want interactive terminal selection when running `script.sh` without arguments, and `libnotify-bin` (usually preinstalled) for the "profile applied" desktop notification:

```bash
sudo apt install -y fzf libnotify-bin
```

*(Optional)* The GNOME Shell theme is only changed if the **User Themes** extension is installed (`sudo apt install gnome-shell-extension-manager` to manage extensions).



## Installation

1. Clone this repository anywhere in your system :
```bash
git clone https://github.com/FreedGB/Theme-Switcher.git
```

2. Make the Python launcher and shell script executable (adapt the path to where you cloned the repository):

```bash
cd Theme-Switcher
chmod +x app.py script.sh vscode_theme.py
```



## Configuration (`~/.config/theme-switcher/profiles.json`)

All user-specific paths, interface options and theme definitions live in **`~/.config/theme-switcher/profiles.json`**, outside the repository, so a `git pull` can never overwrite your profiles. (`$XDG_CONFIG_HOME` is honoured: with `XDG_CONFIG_HOME=/some/dir` the file is `/some/dir/theme-switcher/profiles.json`.)

The first time the app (or `script.sh`) runs, it creates that folder and file from the repository's `default_profiles.json`, which has an empty `profiles` list. An existing file is never touched, and the template is never read again.

> [!IMPORTANT]
> Add at least one profile to that file. Until then the app opens and shows "No profile configured - add some to ~/.config/theme-switcher/profiles.json". Configuration problems (invalid JSON, profile without a name, duplicate names) are shown at the bottom of the window instead of crashing the app.

### 1. Paths

Configure where your wallpapers, themes, and editor settings are located(`~` paths are expanded automatically by both `app.py` and `script.sh`).

| Field | Description |
| :--- | :--- |
| `wallpaper_dir` | Directory containing wallpaper image files. |
| `gtk_themes_dir` | Directory containing GTK themes (used for GTK4 CSS/asset symlinks). `~/.local/share/themes`, `~/.themes` and `/usr/share/themes` are searched too. |
| `vscode_settings_file` | Path of VS Code's `settings.json` (comments and formatting are preserved). |


### 2. Profiles

Add or edit entries in the `profiles` array of your `profiles.json`:


| Field | Description |
| :--- | :--- |
| `name` | Display name shown in the switcher and used to identify the profile. |
| `color_scheme` | GNOME color scheme (`"prefer-dark"`, `"prefer-light"` or `"default"`). |
| `wallpaper` | Filename of the wallpaper inside `wallpaper_dir` (an absolute or `~` path also works). |
| `gtk_theme` | Name of the GTK theme to apply via `gsettings` and symlink into `~/.config/gtk-4.0`. |
| `icon_theme` | Name of the icon theme to apply via `gsettings`. |
| `vscode_theme` | Exact name of the VS Code color theme written to `workbench.colorTheme`. |

Profile names must be unique (if two profiles share a name, only the first one is used).

### 3. Interface options (optional)

```json
"ui": { "animations": true, "light_overlay": false }
```

| Option | Default | Description |
| :--- | :--- | :--- |
| `light_overlay` | `true` | The backdrop and the interface follow the selected profile's `color_scheme` and turn light for light profiles. Set to `false` to keep them dark all the time, which avoids flashing the screen when you flip through a mix of light and dark profiles (the mode tag still shows ☀ Light). |
| `animations` | `true` | Cards slide and resize into place. They are also disabled automatically when the desktop's animations are turned off (GNOME *Settings > Accessibility > Reduce animation*). |



## Usage

### Graphical Switcher (`app.py`)

Launch the GTK4 interface:

```bash
~/Theme-Switcher/app.py
```

- **Type in `Search...`**: Filter profiles by substring match on profile name, wallpaper filename, or GTK theme.

- **`Left` / `Right` arrow keys or Mouse / Trackpad scroll**: Cycle through profiles. While you are typing in the search box, the arrows move the text cursor; they navigate once the box is empty or the cursor is at the matching end. `Home` / `End` jump to the first / last profile (empty search box).

- **What you see**: the selected card shows the profile name; under it, small tags show its mode (dark / light / system), GTK theme, icon theme and VS Code theme (a dashed tag reading *not set* means the profile does not define it), then the dominant colors of the wallpaper. The whole interface switches between a dark and a light look according to the selected profile's `color_scheme`. A counter and the shortcuts are shown below.

- **Click a side card**: Center that card

- **Click the center card or press `Enter`**: Apply the selected profile. On success a notification is shown and the app exits; if a step fails, the window stays open and the reason is displayed.

- **Press `Esc`**: Close without applying.

#### Binding to a GNOME Keyboard Shortcut (optional)

1. Open **Settings -> Keyboard -> View and Customize Shortcuts -> Custom Shortcuts**.
2. Click **+** (Add Shortcut).
3. Set **Name** to `Theme Switcher` and **Command** to `/home/<your-username>/Theme-Switcher/app.py`.
4. Assign your preferred key combination (e.g., `Super + T`).


### Standalone CLI (`script.sh`)

You can also apply or inspect profiles directly from the terminal by running `script.sh`. Here are the available options : 


```
Usage:
script.sh -l, --list                   List available profile names
script.sh -a, --apply <Profile Name>   Apply a specific theme profile
script.sh <Profile Name>               Shorthand for --apply
script.sh                              Interactive selector (uses fzf if installed)
script.sh -h, --help                   Show this help message
```

Examples : 

```bash
# Apply a profile by name
~/Theme-Switcher/script.sh --apply "Green Forest"

# Shorthand apply
~/Theme-Switcher/script.sh "Green Forest"

# List all configured profile names
~/Theme-Switcher/script.sh --list

# Interactive terminal picker (uses fzf if installed)
~/Theme-Switcher/script.sh
```

#### What `script.sh` does (and does not do)

- Every step reports its own failure on stderr, the other steps still run, and the exit status is `0` (all applied), `1` (at least one step failed) or `2` (usage / configuration problem).
- **Nothing is ever silently skipped.** A profile may leave `wallpaper`, `gtk_theme`, `icon_theme` or `vscode_theme` undefined, but each missing one is announced ("this profile defines no wallpaper: the current wallpaper was kept"). In the app, the window then stays open with a yellow "Applied with notes" banner (press `Esc` to close); the CLI prints the same `Warning:` lines.
- **A theme that is not installed is never applied.** If the GTK theme or the icon theme named by a profile cannot be found (`gtk_themes_dir`, `~/.themes`, `~/.local/share/themes`, `/usr/share/themes`, the XDG data directories; same for `icons`), the step is reported as an error and your current theme is kept, instead of letting GNOME fall back to its default theme. `Adwaita`, `Adwaita-dark`, `HighContrast`, `HighContrastInverse` and `Default` are built into GTK and are always accepted.
- **GTK4 / libadwaita**: links to the theme's `gtk.css`, `gtk-dark.css` and `assets` are created in `~/.config/gtk-4.0`. Links left by a previous profile are removed first, so two themes never get mixed. If a file or link that Theme Switcher did not create already exists there, it is moved to `<name>.theme-switcher.bak` instead of being overwritten.
- **VS Code**: only the `workbench.colorTheme` value is edited; comments, formatting and symlinked settings files are kept. A file that cannot be parsed is left untouched and reported.

### Tests

```bash
python3 -m unittest discover -s tests -t .
```

`tests/test_script.py` needs `jq` and replaces `gsettings`/`dconf` with stubs (nothing on your real desktop is changed).

## Appearance customization (`style.css`)

Edit `style.css` to adjust the backdrop opacity, the search pill, card corners and shadows, the slant (`skewX`), chips and the dark/light palettes without modifying `app.py`. Card **sizes** are not in the stylesheet: they are computed from the monitor size by `layout_metrics()` in `switcher_core.py` (centre card = 38 % of the screen width, side cards 26 % and 20 % of that). Thumbnails (2x the card size, so they stay sharp on HiDPI screens) are cached in `$XDG_CACHE_HOME/theme-switcher/thumbs` (`~/.cache/theme-switcher/thumbs`) and generated in the background; unused ones are deleted after 60 days.

## License

This project is licensed under the [MIT License](LICENSE).
