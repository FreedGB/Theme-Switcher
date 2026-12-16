#!/usr/bin/env bash
# Theme Switcher - applies a theme profile: wallpaper, GTK/icon theme,
# color scheme, GNOME Shell theme and VS Code theme.
#
# Exit status:
#   0  everything was applied
#   1  at least one step failed (details on stderr; the other steps still ran)
#   2  usage, environment or configuration problem (nothing was applied)

# No `set -e`: every step reports its own failure through err()/warn() so that
# one failing step cannot silently abort (or silently pass) the others.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# User configuration lives outside the repository, so `git pull` never overwrites it.
# Must match config_path() in switcher_core.py (tests/test_script.py checks it).
case "${XDG_CONFIG_HOME:-}" in
    /*) CONFIG_BASE="$XDG_CONFIG_HOME" ;;
    *)  CONFIG_BASE="$HOME/.config" ;;
esac
CONFIG_DIR="$CONFIG_BASE/theme-switcher"
PROFILES_FILE="$CONFIG_DIR/profiles.json"
DEFAULT_PROFILES_FILE="$SCRIPT_DIR/default_profiles.json"
DEFAULT_WALLPAPER_DIR="~/Pictures/Wallpapers"
GTK4_DIR="$HOME/.config/gtk-4.0"
GTK4_ITEMS=(gtk.css gtk-dark.css assets)

ERRORS=0
WARNINGS=0
WALLPAPER_DIR=""
GTK_THEMES_DIR=""

err()  { printf 'Error: %s\n' "$*" >&2;   ERRORS=$((ERRORS + 1)); }
warn() { printf 'Warning: %s\n' "$*" >&2; WARNINGS=$((WARNINGS + 1)); }
die()  { printf 'Error: %s\n' "$*" >&2; exit 2; }

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
expand_path() {
    case "$1" in
        "~")   printf '%s\n' "$HOME" ;;
        "~/"*) printf '%s\n' "$HOME/${1#\~/}" ;;
        *)     printf '%s\n' "$1" ;;
    esac
}

# cfg <jq path> <default>  : value from .paths (or default when absent)
cfg() { jq -r --arg d "$2" "$1 // \$d" "$PROFILES_FILE"; }

# pf <profile json> <jq path> <default> : value from one profile
pf() { jq -r --arg d "$3" "$2 // \$d" <<< "$1"; }

# gset <schema> <key> <value> : gsettings set, with the failure reported
gset() {
    local out
    if ! out=$(gsettings set "$1" "$2" "$3" 2>&1); then
        err "gsettings set $1 $2 failed: ${out:-unknown error}"
        return 1
    fi
}

# GVariant text-format string literal ( 'it\'s' ), safe for dconf write
dconf_quote() {
    local s="$1"
    s=${s//\\/\\\\}
    s=${s//\'/\\\'}
    printf "'%s'" "$s"
}

# First run: create the config from default_profiles.json (never overwrites an existing file)
init_config() {
    [ -e "$PROFILES_FILE" ] && return 0
    [ -f "$DEFAULT_PROFILES_FILE" ] || return 0     # reported by preflight
    local tmp="$PROFILES_FILE.tmp.$$"
    if mkdir -p "$CONFIG_DIR" && cp -- "$DEFAULT_PROFILES_FILE" "$tmp" && mv -- "$tmp" "$PROFILES_FILE"; then
        printf 'Note: created %s from default_profiles.json\n' "$PROFILES_FILE" >&2
    else
        rm -f -- "$tmp"
        die "cannot create $PROFILES_FILE"
    fi
}

preflight() {
    command -v jq >/dev/null 2>&1 || die "jq is required (sudo apt install jq)"
    init_config
    [ -f "$PROFILES_FILE" ] || die "profiles.json not found at $PROFILES_FILE"
    local msg
    msg=$(jq empty "$PROFILES_FILE" 2>&1) || die "$PROFILES_FILE is not valid JSON: $msg"
}

list_profiles() {
    jq -r '.profiles[]? | .name // empty' "$PROFILES_FILE"
}

# --------------------------------------------------------------------------- #
# GTK and icon themes
# --------------------------------------------------------------------------- #
# GTK3 themes that GTK/libadwaita ship internally: valid even without a directory.
BUILTIN_GTK_THEMES=(Adwaita Adwaita-dark HighContrast HighContrastInverse Default)

is_builtin_gtk_theme() {
    local t
    for t in "${BUILTIN_GTK_THEMES[@]}"; do
        [ "$t" = "$1" ] && return 0
    done
    return 1
}

# XDG data directories, user one first
data_dirs() {
    local IFS=: d
    printf '%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}"
    for d in ${XDG_DATA_DIRS:-/usr/local/share:/usr/share}; do
        printf '%s\n' "$d"
    done
}

theme_search_dirs() {
    local d
    printf '%s\n' "$GTK_THEMES_DIR"
    while IFS= read -r d; do printf '%s\n' "$d/themes"; done < <(data_dirs)
    printf '%s\n' "$HOME/.themes" "/usr/local/share/themes" "/usr/share/themes"
}

icon_search_dirs() {
    local d
    while IFS= read -r d; do printf '%s\n' "$d/icons"; done < <(data_dirs)
    printf '%s\n' "$HOME/.icons" "/usr/local/share/icons" "/usr/share/icons"
}

# find_dir_in <name> <function listing the directories to search>
find_dir_in() {
    local name="$1" d
    shift
    while IFS= read -r d; do
        if [ -n "$d" ] && [ -d "$d/$name" ]; then
            printf '%s\n' "$d/$name"
            return 0
        fi
    done < <("$@")
    return 1
}

# searched_list <function listing directories> : short, readable list for error messages:
# normalised (no "//"), without duplicates, $HOME shown as "~", at most 4 entries.
searched_list() {
    local d seen="|" shown=0 total=0 out=""
    while IFS= read -r d; do
        [ -n "$d" ] || continue
        d=$(printf '%s' "$d" | tr -s '/')
        d=${d%/}
        case "$seen" in *"|$d|"*) continue ;; esac
        seen="$seen$d|"
        total=$((total + 1))
        case "$d" in "$HOME"/*) d="~${d#"$HOME"}" ;; esac
        if [ "$shown" -lt 4 ]; then
            out="${out:+$out, }$d"
            shown=$((shown + 1))
        fi
    done < <("$1")
    if [ "$total" -gt "$shown" ]; then
        out="$out, +$((total - shown)) more"
    fi
    printf '%s' "$out"
}

# is_theme_link <path> : a symlink that points into a themes directory,
# i.e. one that a previous run (or an equivalent manual link) created.
is_theme_link() {
    local target d
    [ -L "$1" ] || return 1
    target=$(readlink "$1") || return 1
    while IFS= read -r d; do
        if [ -n "$d" ]; then
            case "$target" in "$d"/*) return 0 ;; esac
        fi
    done < <(theme_search_dirs)
    return 1
}

# Move a file/link that does not belong to us out of the way, never delete it.
backup_user_item() {
    local item="$1" bak="$1.theme-switcher.bak"
    if [ -e "$bak" ] || [ -L "$bak" ]; then
        bak="$bak.$(date +%Y%m%d%H%M%S)"
    fi
    if mv -- "$item" "$bak"; then
        warn "$item was not created by Theme Switcher; moved to $bak"
    else
        err "cannot back up $item"
        return 1
    fi
}

# link_gtk4_theme <theme dir | "">
# libadwaita/GTK4 apps ignore the gtk-theme setting, they read ~/.config/gtk-4.0.
link_gtk4_theme() {
    local theme_dir="$1" src name dest

    mkdir -p "$GTK4_DIR" || { err "cannot create $GTK4_DIR"; return 1; }

    # 1. Remove links left by the previous profile. Without this, a theme that
    #    has no gtk-4.0 files would leave the previous theme's CSS in place.
    for name in "${GTK4_ITEMS[@]}"; do
        dest="$GTK4_DIR/$name"
        if is_theme_link "$dest"; then
            rm -f -- "$dest"
        fi
    done

    src="$theme_dir/gtk-4.0"
    if [ -z "$theme_dir" ] || [ ! -d "$src" ]; then
        return 0    # no GTK4 files in this theme: libadwaita default look
    fi

    # 2. Link what the theme provides, preserving anything the user put there.
    for name in "${GTK4_ITEMS[@]}"; do
        [ -e "$src/$name" ] || continue
        dest="$GTK4_DIR/$name"
        if [ -e "$dest" ] || [ -L "$dest" ]; then
            backup_user_item "$dest" || continue
        fi
        ln -s -- "$src/$name" "$dest" || err "cannot link $src/$name"
    done
}

# --------------------------------------------------------------------------- #
# Other targets
# --------------------------------------------------------------------------- #
apply_vscode_theme() {
    local settings="$1" theme="$2" out
    if ! command -v python3 >/dev/null 2>&1; then
        err "VS Code theme not applied: python3 is required"
        return 1
    fi
    if ! out=$(python3 "$SCRIPT_DIR/vscode_theme.py" "$settings" "$theme" 2>&1); then
        err "VS Code theme not applied: ${out:-unknown error}"
        return 1
    fi
}

apply_wallpaper() {
    local wp path uri
    wp=$(expand_path "$1")
    case "$wp" in
        /*) path="$wp" ;;
        *)  path="$WALLPAPER_DIR/$wp" ;;
    esac
    if [ ! -f "$path" ]; then
        err "wallpaper not found: $path"
        return 1
    fi
    # percent-encode spaces, parentheses, accents... as required by file:// URIs
    if ! uri=$(python3 -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).absolute().as_uri())' "$path" 2>/dev/null); then
        err "cannot build a file URI for $path (python3 required)"
        return 1
    fi
    gset org.gnome.desktop.background picture-uri "$uri"
    gset org.gnome.desktop.background picture-uri-dark "$uri"
}

# --------------------------------------------------------------------------- #
# Main action
# --------------------------------------------------------------------------- #
apply_profile() {
    local target="$1" profile_json count theme_dir out
    local gtk_theme icon_theme color_scheme vscode_theme wallpaper vscode_settings_file

    profile_json=$(jq -c --arg name "$target" 'first(.profiles[]? | select(.name == $name))' "$PROFILES_FILE") \
        || { err "cannot read $PROFILES_FILE"; return 1; }
    if [ -z "$profile_json" ]; then
        err "Profile '$target' not found in $PROFILES_FILE"
        return 1
    fi
    count=$(jq --arg name "$target" '[.profiles[]? | select(.name == $name)] | length' "$PROFILES_FILE")
    if [ "${count:-1}" -gt 1 ] 2>/dev/null; then
        warn "$count profiles are named '$target'; using the first one"
    fi

    if ! command -v gsettings >/dev/null 2>&1; then
        err "gsettings not found: this script needs a GNOME session"
        return 1
    fi

    WALLPAPER_DIR=$(expand_path "$(cfg '.paths.wallpaper_dir' "$DEFAULT_WALLPAPER_DIR")")
    GTK_THEMES_DIR=$(expand_path "$(cfg '.paths.gtk_themes_dir' '~/.themes')")
    GTK_THEMES_DIR="${GTK_THEMES_DIR%/}"
    vscode_settings_file=$(expand_path "$(cfg '.paths.vscode_settings_file' '~/.config/Code/User/settings.json')")

    color_scheme=$(pf "$profile_json" '.color_scheme' 'prefer-dark')
    wallpaper=$(pf "$profile_json" '.wallpaper' '')
    gtk_theme=$(pf "$profile_json" '.gtk_theme' '')
    icon_theme=$(pf "$profile_json" '.icon_theme' '')
    vscode_theme=$(pf "$profile_json" '.vscode_theme' '')

    # A profile may leave a target undefined. That is allowed, but it is
    # reported so that "nothing happened for X" is never a surprise.

    # 1. GTK theme (+ GNOME Shell theme + GTK4 links)
    if [ -z "$gtk_theme" ]; then
        warn "this profile defines no gtk_theme: the current GTK theme was kept"
    else
        theme_dir=""
        gtk_ok=1
        if theme_dir=$(find_dir_in "$gtk_theme" theme_search_dirs); then
            :
        elif is_builtin_gtk_theme "$gtk_theme"; then
            theme_dir=""
        else
            # Never write a theme name that does not exist: GNOME would silently
            # fall back to its default theme and the previous theme would be lost.
            err "GTK theme '$gtk_theme' not found (searched: $(searched_list theme_search_dirs)); the current GTK theme was kept"
            gtk_ok=0
        fi

        if [ "$gtk_ok" -eq 1 ]; then
            gset org.gnome.desktop.interface gtk-theme "$gtk_theme"

            # User Themes extension. dconf is used (not gsettings) because the
            # schema may be invisible to gsettings when the extension is per-user.
            if command -v dconf >/dev/null 2>&1; then
                out=$(dconf write /org/gnome/shell/extensions/user-theme/name "$(dconf_quote "$gtk_theme")" 2>&1) \
                    || warn "could not set the GNOME Shell theme: ${out:-unknown error}"
            fi

            link_gtk4_theme "$theme_dir"
        fi
    fi

    # 2. Icons and color scheme
    if [ -z "$icon_theme" ]; then
        warn "this profile defines no icon_theme: the current icon theme was kept"
    elif find_dir_in "$icon_theme" icon_search_dirs >/dev/null; then
        gset org.gnome.desktop.interface icon-theme "$icon_theme"
    else
        err "icon theme '$icon_theme' not found (searched: $(searched_list icon_search_dirs)); the current icon theme was kept"
    fi
    if [ -n "$color_scheme" ]; then
        case "$color_scheme" in
            default|prefer-dark|prefer-light)
                gset org.gnome.desktop.interface color-scheme "$color_scheme" ;;
            *)
                err "invalid color_scheme '$color_scheme' (use default, prefer-dark or prefer-light)" ;;
        esac
    fi

    # 3. VS Code
    if [ -z "$vscode_theme" ]; then
        warn "this profile defines no vscode_theme: the VS Code theme was kept"
    elif [ -n "$vscode_settings_file" ]; then
        apply_vscode_theme "$vscode_settings_file" "$vscode_theme"
    fi

    # 4. Wallpaper
    if [ -z "$wallpaper" ]; then
        warn "this profile defines no wallpaper: the current wallpaper was kept"
    else
        apply_wallpaper "$wallpaper"
    fi

    if [ "$ERRORS" -gt 0 ]; then
        printf "Profile '%s' applied with %d error(s)\n" "$target" "$ERRORS"
        return 1
    fi
    if [ "$WARNINGS" -gt 0 ]; then
        echo "Applied profile: $target (with $WARNINGS warning(s))"
    else
        echo "Applied profile: $target"
    fi
    return 0
}

usage() {
    cat <<EOF
Theme Switcher CLI

Usage:
$(basename "$0") -l, --list                   List available profile names
$(basename "$0") -a, --apply <Profile Name>   Apply a specific theme profile
$(basename "$0") <Profile Name>               Shorthand for --apply
$(basename "$0")                              Interactive selector (uses fzf if installed)
$(basename "$0") -h, --help                   Show this help message

Configuration file: $PROFILES_FILE
(created from default_profiles.json on first run; \$XDG_CONFIG_HOME is honoured)

Exit status: 0 success, 1 a step failed, 2 usage/configuration problem.
EOF
}

interactive() {
    local selected
    if command -v fzf >/dev/null 2>&1; then
        selected=$(list_profiles | fzf --prompt="Select Theme > ") || exit 130
        [ -n "$selected" ] || exit 130
        apply_profile "$selected"
    else
        echo "Available profiles:"
        list_profiles | sed 's/^/  - /'
        echo "Run: $0 --apply \"<Profile Name>\""
    fi
}

case "${1:-}" in
    -h|--help)
        usage
        ;;
    -l|--list)
        preflight
        list_profiles
        ;;
    -a|--apply)
        if [ -z "${2:-}" ]; then
            echo "Usage: $0 --apply <Profile Name>" >&2
            exit 2
        fi
        preflight
        apply_profile "$2"
        ;;
    "")
        preflight
        interactive
        ;;
    -*)
        echo "Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
    *)
        preflight
        apply_profile "$1"
        ;;
esac
