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
theme-switcher/
├── app.py          # GTK4 coverflow-style UI launcher
├── profiles.json   # Paths and theme profiles (single source of truth)
├── script.sh       # Applies a theme profile (usable via app.py or CLI)
├── style.css       # Custom GTK4 CSS styling for the floating UI
├── LICENSE         # MIT License
└── README.md       # Project documentation
```



## Prerequisites

Install the required system packages on Ubuntu/Debian:

```bash
sudo apt update
sudo apt install -y python3-gi python3-gi-cairo gir1.2-gtk-4.0 python3-pil jq
```

*(Optional)* Install `fzf` if you want interactive terminal selection when running `script.sh` without arguments:

```bash
sudo apt install -y fzf
```



## Installation

1. Clone this repository anywhere in your system :
```bash
git clone https://github.com/FreedGB/Theme-Switcher.git
```

2. Make the Python launcher and shell script executable:

```bash
chmod +x ~/theme-switcher/app.py ~/theme-switcher/script.sh
```



## Configuration (`profiles.json`)

All user-specific paths and theme definitions live in `profiles.json`. The one in this repository is an editable template.

> [!IMPORTANT]
> Add your config into the `profiles.json` file. Otherwise, the app won't open up.

### 1. Paths

Configure where your wallpapers, themes, and editor settings are located(`~` paths are expanded automatically by both `app.py` and `script.sh`).

| Field | Description |
| :--- | :--- |
| `wallpaper_dir` | Directory containing wallpaper image files. |
| `gtk_themes_dir` | Directory containing GTK themes (used for GTK4 CSS/asset symlinks) |
| `vscode_settings_file` | Directory containing GTK themes (used for GTK4 CSS/asset symlinks) |


### 2. Profiles

Add or edit entries in the `profiles` array in `profiles.json`:


| Field | Description |
| :--- | :--- |
| `name` | Display name shown in the switcher and used to identify the profile. |
| `color_scheme` | GNOME color scheme (`"prefer-dark"` or `"default"`). |
| `wallpaper` | Filename of the wallpaper inside `wallpaper_dir`. |
| `gtk_theme` | Name of the GTK theme to apply via `gsettings` and symlink into `~/.config/gtk-4.0`. |
| `icon_theme` | Name of the icon theme to apply via `gsettings`. |
| `vscode_theme` | Exact name of the VS Code color theme written to `workbench.colorTheme`. |



## Usage

### Graphical Switcher (`app.py`)

Launch the GTK4 interface:

```bash
~/theme-switcher/app.py
```

- **Type in `Search...`**: Filter profiles by substring match on profile name, wallpaper filename, or GTK theme.

- **`Left` / `Right` arrow keys or Mouse / Trackpad scroll**: Cycle through profiles (works even while the search box is focused).

- **Click a side card**: Center that card

- **Click the center card or press `Enter`**: Apply the selected profile and exit cleanly.

- **Press `Esc`**: Close without applying.

#### Binding to a GNOME Keyboard Shortcut (optional)

1. Open **Settings -> Keyboard -> View and Customize Shortcuts -> Custom Shortcuts**.
2. Click **+** (Add Shortcut).
3. Set **Name** to `Theme Switcher` and **Command** to `/home/<your-username>/theme-switcher/app.py`.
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
~/theme-switcher/script.sh --apply "Green Forest"

# Shorthand apply
~/theme-switcher/script.sh "Green Forest"

# List all configured profile names
~/theme-switcher/script.sh --list

# Interactive terminal picker (uses fzf if installed)
~/theme-switcher/script.sh
```

## Appearance customization (`sytle.css`)

Edit `style.css` to adjust window transparency, search pill appearance, side-card slant (skewX), border highlights, or slot sizes without modifying `app.py`. Pre-cropped thumbnails are cached in `/tmp/wall_switcher_cache`.

## License

This project is licensed under the [MIT License](LICENSE).
