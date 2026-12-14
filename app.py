#!/usr/bin/env python3
"""Theme Switcher - GTK4 coverflow-style launcher.

All the logic that does not need GTK (configuration, thumbnails, carousel
layout, scroll handling) lives in switcher_core.py; this file is the GTK glue.
Requires GTK >= 4.8 for the cover-fit of the cards (4.6 works, with a plainer look).
"""
import os
import shutil
import subprocess
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

import switcher_core as core

BASE_DIR = Path(__file__).resolve().parent
PROFILES_FILE = Path(os.environ.get("PROFILES_FILE") or BASE_DIR / "profiles.json")
STYLE_FILE = BASE_DIR / "style.css"
SWITCHER_SCRIPT = BASE_DIR / "script.sh"

APPLY_TIMEOUT_S = 20      # script.sh normally takes well under a second
PREFETCH_RADIUS = 3       # thumbnails prepared ahead of time on each side of the selection
MAX_TEXTURES = 16         # decoded thumbnails kept in memory (~2.8 MB each)

SLOT_CLASSES = {
    -2: "slot-m2",
    -1: "slot-m1",
     0: "slot-0",
     1: "slot-p1",
     2: "slot-p2",
}


class WallpaperSwitcherWindow(Gtk.ApplicationWindow):
    def __init__(self, app, executor):
        super().__init__(application=app, title="Theme Switcher")
        self.executor = executor
        self.set_default_size(1120, 440)
        self.set_decorated(False)

        self.config = core.load_config(PROFILES_FILE)
        self.profiles = self.config.profiles
        self.filtered = list(self.profiles)
        self.selected_idx = 0
        self.slots = []

        self._textures = OrderedDict()   # thumbnail path -> Gdk.Texture (LRU)
        self._pending = set()            # wallpaper paths being processed by a worker
        self._unavailable = {}           # wallpaper path -> reason (missing, unreadable...)
        self._scroll = core.ScrollAccumulator()
        self._applying = False
        self._closed = False
        self._apply_proc = None
        self._apply_cancellable = None
        self._apply_timeout_id = 0
        self._apply_timed_out = False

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
        self.search_entry.set_sensitive(bool(self.profiles))
        self.search_entry.connect("search-changed", self.on_search_changed)
        root.append(self.search_entry)

        self.strip_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.strip_box.set_halign(Gtk.Align.CENTER)
        self.strip_box.set_valign(Gtk.Align.CENTER)
        root.append(self.strip_box)

        self.empty_label = Gtk.Label(label="No matching themes")
        self.empty_label.add_css_class("wall-badge")
        self.empty_label.set_visible(False)
        root.append(self.empty_label)

        # Feedback line: configuration problems, "Applying...", apply errors
        self.status_label = Gtk.Label()
        self.status_label.add_css_class("status-banner")
        self.status_label.set_wrap(True)
        self.status_label.set_max_width_chars(80)
        self.status_label.set_justify(Gtk.Justification.CENTER)
        self.status_label.set_visible(False)
        root.append(self.status_label)

        # Build 5 persistent slot widgets (-2, -1, 0, 1, 2) once
        for offset in (-2, -1, 0, 1, 2):
            overlay = Gtk.Overlay()
            overlay.add_css_class("card-slot")

            picture = Gtk.Picture()
            if hasattr(picture, "set_content_fit"):          # GTK >= 4.8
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
        scroll_ctrl.connect("scroll-end", self.on_scroll_end)
        self.add_controller(scroll_ctrl)

        if self.config.problems:
            shown = core.summarize_errors("\n".join(self.config.problems), hint="")
            self._set_status(shown, "warning" if self.profiles else "error")

        self.update_strip()

    # ------------------------------------------------------------------ #
    # Status banner
    # ------------------------------------------------------------------ #
    def _set_status(self, text, kind="info"):
        for cls in ("info", "warning", "error"):
            self.status_label.remove_css_class(cls)
        if not text:
            self.status_label.set_visible(False)
            return
        self.status_label.add_css_class(kind)
        self.status_label.set_label(text)
        self.status_label.set_visible(True)

    # ------------------------------------------------------------------ #
    # Search / selection
    # ------------------------------------------------------------------ #
    def on_search_changed(self, entry):
        self.filtered = core.filter_profiles(self.profiles, entry.get_text())
        self.selected_idx = 0
        self.update_strip()

    def move_selection(self, delta: int):
        if not self.filtered:
            return
        self.selected_idx = (self.selected_idx + delta) % len(self.filtered)
        self.update_strip()

    def jump_to(self, idx: int):
        if not self.filtered:
            return
        self.selected_idx = max(0, min(idx, len(self.filtered) - 1))
        self.update_strip()

    # ------------------------------------------------------------------ #
    # Thumbnails (generated off the UI thread)
    # ------------------------------------------------------------------ #
    def _load_texture(self, thumb_path):
        key = str(thumb_path)
        tex = self._textures.get(key)
        if tex is not None:
            self._textures.move_to_end(key)
            return tex
        try:
            tex = Gdk.Texture.new_from_filename(key)       # GTK >= 4.6
        except GLib.Error:
            return None
        self._textures[key] = tex
        while len(self._textures) > MAX_TEXTURES:
            self._textures.popitem(last=False)
        return tex

    def _texture_for(self, wallpaper_path):
        """Texture to display now, or None while the thumbnail is being generated."""
        if wallpaper_path is None or str(wallpaper_path) in self._unavailable:
            try:
                return self._load_texture(core.placeholder_path())
            except OSError:
                return None
        thumb = core.cached_thumb_path(wallpaper_path)
        if thumb is None:
            self._request_thumb(wallpaper_path)
            return None
        return self._load_texture(thumb)

    def _request_thumb(self, wallpaper_path):
        key = str(wallpaper_path)
        if self._closed or key in self._pending or key in self._unavailable:
            return
        self._pending.add(key)
        try:
            future = self.executor.submit(core.build_thumb_or_placeholder, wallpaper_path)
        except RuntimeError:                               # executor already shut down
            self._pending.discard(key)
            return
        # The callback runs in the worker thread: only hand over to the GTK main loop.
        future.add_done_callback(lambda f, k=key: GLib.idle_add(self._on_thumb_ready, k, f))

    def _on_thumb_ready(self, key, future):
        self._pending.discard(key)
        if self._closed or future.cancelled():
            return GLib.SOURCE_REMOVE
        try:
            result = future.result()
            if not result.ok:
                self._unavailable[key] = result.error
        except Exception as e:                             # defensive: never break the main loop
            self._unavailable[key] = str(e)
        self.update_strip()
        return GLib.SOURCE_REMOVE

    def _prefetch(self):
        """Prepare the thumbnails just outside the visible range so navigation stays instant."""
        n = len(self.filtered)
        for d in range(1, PREFETCH_RADIUS + 1):
            for off in (d, -d):
                path = self.filtered[(self.selected_idx + off) % n]["wallpaper_path"]
                if path is not None and core.cached_thumb_path(path) is None:
                    self._request_thumb(path)

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #
    def update_strip(self):
        n = len(self.filtered)
        if n == 0:
            self.strip_box.set_visible(False)
            self.empty_label.set_label(
                "No matching themes" if self.profiles else "No profile configured - see README (profiles.json)")
            self.empty_label.set_visible(True)
            return

        self.strip_box.set_visible(True)
        self.empty_label.set_visible(False)
        visible = set(core.visible_offsets(n))

        # Centre first, so its thumbnail is requested before the neighbours'
        for slot in sorted(self.slots, key=lambda s: abs(s["offset"])):
            offset = slot["offset"]
            overlay = slot["overlay"]
            picture = slot["picture"]
            badge = slot["badge"]

            if offset not in visible:
                overlay.set_visible(False)
                slot["target_idx"] = None
                continue

            idx = (self.selected_idx + offset) % n
            item = self.filtered[idx]

            for cls in SLOT_CLASSES.values():
                overlay.remove_css_class(cls)
            overlay.add_css_class(SLOT_CLASSES[offset])

            overlay.set_visible(True)
            picture.set_paintable(self._texture_for(item["wallpaper_path"]))
            slot["target_idx"] = idx

            overlay.remove_css_class("card-center")
            overlay.remove_css_class("card-side")
            overlay.add_css_class("card-center" if offset == 0 else "card-side")

            if offset == 0:
                reason = self._unavailable.get(str(item["wallpaper_path"])) if item["wallpaper_path"] else None
                badge.set_label(item["name"] + ("   \u26a0 wallpaper unavailable" if reason else ""))
                badge.set_tooltip_text(reason or None)
                badge.set_visible(True)
            else:
                badge.set_visible(False)

        self._prefetch()

    # ------------------------------------------------------------------ #
    # Input
    # ------------------------------------------------------------------ #
    def on_slot_clicked(self, _gesture, _n_press, _x, _y, offset):
        if self._applying:
            return
        target_slot = next((s for s in self.slots if s["offset"] == offset), None)
        if not target_slot or target_slot["target_idx"] is None:
            return
        self.selected_idx = target_slot["target_idx"]
        self.update_strip()
        if offset == 0:
            self.apply_current()

    def on_scroll(self, _ctrl, dx, dy):
        if self._applying:
            return True
        delta = dy if abs(dy) >= abs(dx) else dx
        step = self._scroll.feed(delta, GLib.get_monotonic_time() / 1000.0)
        if step:
            self.move_selection(step)
        return True

    def on_scroll_end(self, _ctrl):
        self._scroll.reset()

    def on_key_pressed(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self.close_app()
            return True
        if self._applying:
            return True

        text = self.search_entry.get_text()
        pos = self.search_entry.get_position()

        # While the user is editing text, the keys keep their editing meaning
        # (cursor movement); they navigate the carousel only when the search
        # box is empty or the cursor is already at the matching end.
        if keyval == Gdk.KEY_Left:
            if text and pos > 0:
                return False
            self.move_selection(-1)
            return True
        if keyval == Gdk.KEY_Right:
            if text and pos < len(text):
                return False
            self.move_selection(1)
            return True
        if keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home):
            if text:
                return False
            self.jump_to(0)
            return True
        if keyval in (Gdk.KEY_End, Gdk.KEY_KP_End):
            if text:
                return False
            self.jump_to(len(self.filtered) - 1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.apply_current()
            return True
        return False

    # ------------------------------------------------------------------ #
    # Applying a profile (asynchronous, with feedback)
    # ------------------------------------------------------------------ #
    def apply_current(self):
        if self._applying or not self.filtered:
            return
        name = self.filtered[self.selected_idx]["name"]
        self._applying = True
        self._apply_timed_out = False
        self._set_status(f"Applying \u201c{name}\u201d\u2026", "info")

        try:
            launcher = Gio.SubprocessLauncher.new(
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE)
            launcher.setenv("PROFILES_FILE", str(PROFILES_FILE), True)
            # run through bash: works even if the exec bit was lost (zip, some file managers)
            proc = launcher.spawnv(["bash", str(SWITCHER_SCRIPT), "--apply", name])
        except GLib.Error as e:
            self._apply_failed(f"Could not run {SWITCHER_SCRIPT.name}: {e.message}")
            return

        self._apply_proc = proc
        self._apply_cancellable = Gio.Cancellable()
        self._apply_timeout_id = GLib.timeout_add_seconds(APPLY_TIMEOUT_S, self._on_apply_timeout)
        proc.communicate_utf8_async(None, self._apply_cancellable, self._on_apply_done, name)

    def _on_apply_timeout(self):
        self._apply_timeout_id = 0
        self._apply_timed_out = True
        if self._apply_proc is not None:
            self._apply_proc.force_exit()
        if self._apply_cancellable is not None:
            self._apply_cancellable.cancel()
        return GLib.SOURCE_REMOVE

    def _on_apply_done(self, proc, result, name):
        if self._apply_timeout_id:
            GLib.source_remove(self._apply_timeout_id)
            self._apply_timeout_id = 0
        if self._closed:
            return
        try:
            _ok, stdout, stderr = proc.communicate_utf8_finish(result)
        except GLib.Error as e:
            if self._apply_timed_out:
                self._apply_failed(f"Timed out after {APPLY_TIMEOUT_S} s while applying \u201c{name}\u201d.")
            else:
                self._apply_failed(f"Could not read the result of {SWITCHER_SCRIPT.name}: {e.message}")
            return

        if proc.get_successful():
            notes = (stderr or "").strip()
            if notes:
                # Applied, but some things were skipped (nothing to apply, backup made...):
                # stay open so the message is actually read; Esc closes.
                self._applying = False
                self._set_status("Applied with notes:\n" + core.summarize_errors(notes), "warning")
            else:
                self._notify(f"Profile \u201c{name}\u201d applied")
                self.close_app()
        else:
            self._apply_failed(core.summarize_errors(stderr or stdout))

    def _apply_failed(self, message):
        """Stay open and show why, instead of closing as if everything worked."""
        self._applying = False
        self._set_status(message, "error")

    def _notify(self, text):
        exe = shutil.which("notify-send")
        if exe:
            subprocess.Popen(
                [exe, "--app-name=Theme Switcher", "--icon=preferences-desktop-theme", "Theme Switcher", text],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def close_app(self):
        self._closed = True
        app = self.get_application()
        if app is not None:
            app.quit()


class SwitcherApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="local.desktop.ThemeSwitcher")
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="thumbs")
        self._css_loaded = False

    def _load_css(self):
        if self._css_loaded or not STYLE_FILE.exists():
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(STYLE_FILE))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_USER,
        )
        self._css_loaded = True

    def do_activate(self):
        win = self.get_active_window()
        if win is None:                       # a second launch just raises the existing window
            self._load_css()
            win = WallpaperSwitcherWindow(self, self.executor)
            self.executor.submit(core.prune_cache)
        win.present()

    def do_shutdown(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
        Gtk.Application.do_shutdown(self)


if __name__ == "__main__":
    app = SwitcherApp()
    raise SystemExit(app.run())
