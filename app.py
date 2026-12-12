#!/usr/bin/env python3
import json
import subprocess
from pathlib import Path
from PIL import Image, ImageOps

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib

BASE_DIR = Path(__file__).resolve().parent
PROFILES_FILE = BASE_DIR / "profiles.json"
STYLE_FILE = BASE_DIR / "style.css"
SWITCHER_SCRIPT = BASE_DIR / "script.sh"
CACHE_DIR = Path("/tmp/wall_switcher_cache")


PREVIEW_SIZE = (660, 360)  # Large enough for the center card; CSS + COVER scales side cards

SLOT_CLASSES = {
    -2: "slot-m2",
    -1: "slot-m1",
     0: "slot-0",
     1: "slot-p1",
     2: "slot-p2",
}


def load_config():
    with PROFILES_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)

    paths = data.get("paths", {})
    wallpaper_dir = Path(paths.get("wallpaper_dir", "~/Pictures/Wallpapers")).expanduser()
    profiles = data.get("profiles", [])
    return wallpaper_dir, profiles


def get_cropped_thumb(src_path: Path) -> str:
    width, height = PREVIEW_SIZE
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not src_path.exists():
        out_path = CACHE_DIR / f"missing_{width}x{height}.png"
        if not out_path.exists():
            Image.new("RGB", (width, height), (49, 50, 68)).save(out_path)
        return str(out_path)

    stat = src_path.stat()
    key = f"{src_path.stem}_{int(stat.st_mtime)}_{width}x{height}.png"
    out_path = CACHE_DIR / key
    if not out_path.exists():
        with Image.open(src_path) as img:
            img = img.convert("RGB")
            fitted = ImageOps.fit(img, (width, height), method=Image.Resampling.LANCZOS)
            fitted.save(out_path, "PNG")
    return str(out_path)



class WallpaperSwitcherWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Theme Switcher")
        self.set_default_size(1120, 440)
        self.set_decorated(False)

        self.wallpaper_dir, self.profiles = load_config()
        self.filtered = list(self.profiles)
        self.selected_idx = 0
        self.slots = []

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
        root.set_valign(Gtk.Align.CENTER)
        root.set_halign(Gtk.Align.CENTER)
        root.set_margin_top(24)
        root.set_margin_bottom(24)
        root.set_margin_start(24)
        root.set_margin_end(24)
        self.set_child(root)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search...")
        self.search_entry.add_css_class("search-pill")
        self.search_entry.set_halign(Gtk.Align.CENTER)
        self.search_entry.connect("search-changed", self.on_search_changed)
        self.search_entry.connect("activate", self.on_activate_selected)
        root.append(self.search_entry)

        self.strip_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.strip_box.set_halign(Gtk.Align.CENTER)
        self.strip_box.set_valign(Gtk.Align.CENTER)
        root.append(self.strip_box)

        self.empty_label = Gtk.Label(label="No matching themes")
        self.empty_label.add_css_class("wall-badge")
        self.empty_label.set_visible(False)
        root.append(self.empty_label)

        # Build 5 persistent slot widgets (-2, -1, 0, 1, 2) once
        for offset in (-2, -1, 0, 1, 2):
            overlay = Gtk.Overlay()
            overlay.add_css_class("card-slot")

            picture = Gtk.Picture()
            picture.set_content_fit(Gtk.ContentFit.COVER)
            overlay.set_child(picture)

            badge = Gtk.Label()
            badge.add_css_class("wall-badge")
            badge.set_halign(Gtk.Align.CENTER)
            badge.set_valign(Gtk.Align.END)
            badge.set_margin_bottom(14)
            overlay.add_overlay(badge)

            click = Gtk.GestureClick()
            click.connect("released", self.on_slot_clicked, offset)
            overlay.add_controller(click)

            self.strip_box.append(overlay)
            self.slots.append({
                "offset": offset,
                "overlay": overlay,
                "picture": picture,
                "badge": badge,
                "target_idx": None,
            })

        # Keyboard navigation (CAPTURE phase so Left/Right work while typing in search)
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self.on_key_pressed)
        self.add_controller(key_ctrl)

        # Scroll wheel / trackpad navigation
        scroll_ctrl = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll_ctrl.connect("scroll", self.on_scroll)
        self.add_controller(scroll_ctrl)

        self.update_strip()

    def on_search_changed(self, entry):
        query = entry.get_text().strip().lower()
        if not query:
            self.filtered = list(self.profiles)
        else:
            self.filtered = [
                p for p in self.profiles
                if query in p.get("name", "").lower()
                or query in p.get("wallpaper", "").lower()
                or query in p.get("gtk_theme", "").lower()
            ]
        self.selected_idx = 0
        self.update_strip()

    def move_selection(self, delta: int):
        if not self.filtered:
            return
        self.selected_idx = (self.selected_idx + delta) % len(self.filtered)
        self.update_strip()

    def update_strip(self):
        n = len(self.filtered)
        if n == 0:
            self.strip_box.set_visible(False)
            self.empty_label.set_visible(True)
            return

        self.strip_box.set_visible(True)
        self.empty_label.set_visible(False)

        for slot in self.slots:
            offset = slot["offset"]
            overlay = slot["overlay"]
            picture = slot["picture"]
            badge = slot["badge"]

            if n < 5 and abs(offset) > n // 2:
                overlay.set_visible(False)
                slot["target_idx"] = None
                continue

            idx = (self.selected_idx + offset) % n
            item = self.filtered[idx]

            src_path = self.wallpaper_dir / item.get("wallpaper", "")
            thumb_path = get_cropped_thumb(src_path)

            for cls in SLOT_CLASSES.values():
                overlay.remove_css_class(cls)
            overlay.add_css_class(SLOT_CLASSES[offset])

            overlay.set_visible(True)
            picture.set_filename(thumb_path)
            slot["target_idx"] = idx

            overlay.remove_css_class("card-center")
            overlay.remove_css_class("card-side")
            overlay.add_css_class("card-center" if offset == 0 else "card-side")

            if offset == 0:
                badge.set_label(item.get("name", "Unknown"))
                badge.set_visible(True)
            else:
                badge.set_visible(False)

    def on_slot_clicked(self, _gesture, _n_press, _x, _y, offset):
        target_slot = next((s for s in self.slots if s["offset"] == offset), None)
        if not target_slot or target_slot["target_idx"] is None:
            return
        self.selected_idx = target_slot["target_idx"]
        self.update_strip()
        if offset == 0:
            self.apply_current()

    def on_scroll(self, _ctrl, dx, dy):
        delta = 1 if (dy > 0 or dx > 0) else (-1 if (dy < 0 or dx < 0) else 0)
        if delta != 0:
            self.move_selection(delta)
            return True
        return False

    def on_activate_selected(self, _entry):
        self.apply_current()

    def apply_current(self):
        if not self.filtered:
            return
        chosen = self.filtered[self.selected_idx]["name"]
        subprocess.Popen(
            [str(SWITCHER_SCRIPT), "--apply", chosen],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.hide()
        GLib.idle_add(self._finish_quit)

    def _finish_quit(self):
        app = self.get_application()
        if app is not None:
            app.quit()
        return False

    def on_key_pressed(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self.get_application().quit()
            return True
        if keyval == Gdk.KEY_Left:
            self.move_selection(-1)
            return True
        if keyval == Gdk.KEY_Right:
            self.move_selection(1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.apply_current()
            return True
        return False

class SwitcherApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="local.desktop.ThemeSwitcher")

    def do_activate(self):
        if STYLE_FILE.exists():
            provider = Gtk.CssProvider()
            provider.load_from_path(str(STYLE_FILE))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_USER,
            )
        win = WallpaperSwitcherWindow(self)
        win.present()


if __name__ == "__main__":
    app = SwitcherApp()
    raise SystemExit(app.run())