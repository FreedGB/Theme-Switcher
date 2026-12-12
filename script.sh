#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILES_FILE="${PROFILES_FILE:-$SCRIPT_DIR/profiles.json}"

if [ ! -f "$PROFILES_FILE" ]; then
    echo "Error: profiles.json not found at $PROFILES_FILE" >&2
    exit 1
fi

expand_path() {
    local p="$1"
    if [[ "$p" == "~"* ]]; then
        printf '%s\n' "${p/#\~/$HOME}"
    else
        printf '%s\n' "$p"
    fi
}

list_profiles() {
    jq -r '.profiles[].name' "$PROFILES_FILE"
}

apply_profile() {
    local target_name="$1"
    local profile_json
    profile_json=$(jq -c --arg name "$target_name" '.profiles[] | select(.name == $name)' "$PROFILES_FILE")

    if [ -z "$profile_json" ]; then
        echo "Error: Profile '$target_name' not found in $PROFILES_FILE" >&2
        return 1
    fi

    local wallpaper_dir gtk_themes_dir firefox_themes_dir vscode_settings_file
    wallpaper_dir=$(expand_path "$(jq -r '.paths.wallpaper_dir // "~/Pictures/Wallpapers"' "$PROFILES_FILE")")
    gtk_themes_dir=$(expand_path "$(jq -r '.paths.gtk_themes_dir // "~/.themes"' "$PROFILES_FILE")")
    vscode_settings_file=$(expand_path "$(jq -r '.paths.vscode_settings_file // "~/.config/Code/User/settings.json"' "$PROFILES_FILE")")

    local color_scheme wallpaper gtk_theme icon_theme vscode_theme firefox_theme
    color_scheme=$(jq -r '.color_scheme // "prefer-dark"' <<< "$profile_json")
    wallpaper=$(jq -r '.wallpaper // ""' <<< "$profile_json")
    gtk_theme=$(jq -r '.gtk_theme // ""' <<< "$profile_json")
    icon_theme=$(jq -r '.icon_theme // ""' <<< "$profile_json")
    vscode_theme=$(jq -r '.vscode_theme // ""' <<< "$profile_json")

    # 1. GNOME GTK theme, icons, and light/dark color scheme
    if [ -n "$gtk_theme" ]; then
        gsettings set org.gnome.desktop.interface gtk-theme "$gtk_theme"
        dconf write /org/gnome/shell/extensions/user-theme/name "'$gtk_theme'" || true

        # Link GTK4 theme CSS & assets
        mkdir -p "$HOME/.config/gtk-4.0"
        [ -f "$gtk_themes_dir/$gtk_theme/gtk-4.0/gtk.css" ] && \
            ln -sf "$gtk_themes_dir/$gtk_theme/gtk-4.0/gtk.css" "$HOME/.config/gtk-4.0/gtk.css"
        [ -f "$gtk_themes_dir/$gtk_theme/gtk-4.0/gtk-dark.css" ] && \
            ln -sf "$gtk_themes_dir/$gtk_theme/gtk-4.0/gtk-dark.css" "$HOME/.config/gtk-4.0/gtk-dark.css"
        if [ -d "$gtk_themes_dir/$gtk_theme/gtk-4.0/assets" ]; then
            ln -sfn "$gtk_themes_dir/$gtk_theme/gtk-4.0/assets" "$HOME/.config/gtk-4.0/assets"
        fi
    fi

    [ -n "$icon_theme" ] && gsettings set org.gnome.desktop.interface icon-theme "$icon_theme"
    [ -n "$color_scheme" ] && gsettings set org.gnome.desktop.interface color-scheme "$color_scheme"

    # 2. VS Code theme
    if [ -n "$vscode_theme" ] && [ -n "$vscode_settings_file" ]; then
        mkdir -p "$(dirname "$vscode_settings_file")"
        [ ! -f "$vscode_settings_file" ] && echo "{}" > "$vscode_settings_file"
        jq --arg theme "$vscode_theme" '."workbench.colorTheme" = $theme' "$vscode_settings_file" > "$vscode_settings_file.tmp" \
            && mv "$vscode_settings_file.tmp" "$vscode_settings_file"
    fi

    # 3. Desktop wallpaper
    if [ -n "$wallpaper" ]; then
        local wallpaper_path="$wallpaper_dir/$wallpaper"
        if [ -f "$wallpaper_path" ]; then
            gsettings set org.gnome.desktop.background picture-uri "file://$wallpaper_path"
            gsettings set org.gnome.desktop.background picture-uri-dark "file://$wallpaper_path"
        else
            echo "Warning: Wallpaper file not found at $wallpaper_path" >&2
        fi
    fi

    echo "Applied profile: $target_name"
    return 0
}

case "${1:-}" in
    --list|-l)
        list_profiles
        ;;
    --apply|-a)
        if [ -z "${2:-}" ]; then
            echo "Usage: $0 --apply <Profile Name>" >&2
            exit 1
        fi
        apply_profile "$2"
        ;;
    --help|-h)
        cat <<EOF
Theme Switcher CLI

Usage:
$(basename "$0") -l, --list                   List available profile names
$(basename "$0") -a, --apply <Profile Name>   Apply a specific theme profile
$(basename "$0") <Profile Name>               Shorthand for --apply
$(basename "$0")                              Interactive selector (uses fzf if installed)
$(basename "$0") -h, --help                   Show this help message

Environment Variables:
PROFILES_FILE        Path to profiles config (default: $SCRIPT_DIR/profiles.json)
EOF
        ;;
    "")
        if command -v fzf >/dev/null 2>&1; then
            SELECTED=$(list_profiles | fzf --prompt="Select Theme > ")
            [ -n "$SELECTED" ] && apply_profile "$SELECTED"
        else
            echo "Available profiles:"
            list_profiles | sed 's/^/  - /'
            echo "Run: $0 --apply \"<Profile Name>\""
        fi
        ;;
    *)
        apply_profile "$1"
        ;;
esac