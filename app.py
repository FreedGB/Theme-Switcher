#!/usr/bin/env python3
"""Theme Switcher - GTK4 coverflow-style launcher.

All the logic that does not need GTK (configuration, thumbnails, palette, carousel
geometry, animation maths, scroll handling) lives in switcher_core.py; this file
is the GTK glue.

Developed and checked against GTK 4.14 (Ubuntu 24.04). Older 4.x releases may work
with a plainer look, GTK 4.6 (Ubuntu 22.04) is untested.
"""
import html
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
PROFILES_FILE = core.config_path()      # ~/.config/theme-switcher/profiles.json (see ensure_config)
STYLE_FILE = BASE_DIR / "style.css"
SWITCHER_SCRIPT = BASE_DIR / "script.sh"

APPLY_TIMEOUT_S = 20      # script.sh normally takes well under a second
PREFETCH_RADIUS = 3       # thumbnails prepared ahead of time on each side of the selection
MAX_TEXTURES = 16         # decoded thumbnails kept in memory (~2.8 MB each)
OFFSETS = (-2, -1, 0, 1, 2)

HINT = "{pos} / {n}     \u00b7     \u2190 \u2192  navigate     \u00b7     Enter  apply     \u00b7     Esc  close"


def _esc(text):
    return html.escape(str(text), quote=False)     # Pango markup: & < > only


class WallpaperSwitcherWindow(Gtk.ApplicationWindow):
    def __init__(self, app, executor):
        super().__init__(application=app, title="Theme Switcher")
        self.executor = executor
        self.set_decorated(False)

        init = core.ensure_config(PROFILES_FILE)          # first launch: create it from default_profiles.json
        self.config = core.load_config(PROFILES_FILE)
        if init.error:
            self.config.problems.insert(0, init.error)
        self.profiles = self.config.profiles
        self.filtered = list(self.profiles)
        self.selected_idx = 0
        self.slots = []

        self._animations = bool(self.config.ui["animations"])
        self._light_overlay = bool(self.config.ui["light_overlay"])
        self._layout = core.layout_metrics(*self._screen_size())
        self.maximize()

        self._textures = OrderedDict()   # thumbnail path -> Gdk.Texture (LRU)
        self._pending = set()            # wallpaper paths being processed by a worker
        self._unavailable = {}           # wallpaper path -> reason (missing, unreadable...)
        self._palettes = {}              # wallpaper path -> (Gdk.Texture | None, number of colors)
        self._palette_pending = set()
        self._geo = {}                   # offset -> core.Geo currently displayed
        self._anim_from = None
        self._anim_t0 = None
        self._tick_id = 0
        self._scroll = core.ScrollAccumulator()
        self._applying = False
        self._closed = False
        self._apply_proc = None
        self._apply_cancellable = None
        self._apply_timeout_id = 0
        self._apply_timed_out = False

        # ---- widget tree -------------------------------------------------
        self.outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.outer.add_css_class("ts-root")
        self.outer.add_css_class("ts-overlay")
        self.outer.add_css_class("scheme-dark")
        self.outer.set_hexpand(True)
        self.outer.set_vexpand(True)
        self.set_child(self.outer)

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.root.set_halign(Gtk.Align.CENTER)
        self.root.set_valign(Gtk.Align.CENTER)
        self.root.set_hexpand(True)
        self.root.set_vexpand(True)
        self.root.set_margin_top(24)
        self.root.set_margin_bottom(24)
        self.root.set_margin_start(24)
        self.root.set_margin_end(24)
        self.outer.append(self.root)

        self.search_entry = Gtk.SearchEntry()
        if hasattr(self.search_entry, "set_placeholder_text"):     # GTK >= 4.10
            self.search_entry.set_placeholder_text("Search...")
        self.search_entry.add_css_class("search-pill")
        self.search_entry.set_halign(Gtk.Align.CENTER)
        self.search_entry.set_sensitive(bool(self.profiles))
        self.search_entry.connect("search-changed", self.on_search_changed)
        self.root.append(self.search_entry)

        # The cards live in a Gtk.Fixed so each gets exactly the size and position
        # computed by core.slot_geometry(); that is also what makes sliding possible.
        self.strip = Gtk.Fixed()
        self.strip.set_halign(Gtk.Align.CENTER)
        self.strip.set_size_request(self._layout.stage_width, self._layout.stage_height)
        self.root.append(self.strip)

        self.empty_label = Gtk.Label(label="No matching themes")
        self.empty_label.add_css_class("wall-badge")
        self.empty_label.set_visible(False)
        self.root.append(self.empty_label)

        # Details of the selected profile
        self.meta_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.meta_box.set_halign(Gtk.Align.CENTER)
        self.meta_box.set_margin_top(10)
        self.chips = {}
        for key in ("mode", "gtk", "icons", "code"):
            chip = Gtk.Label()
            chip.add_css_class("chip")
            self.meta_box.append(chip)
            self.chips[key] = chip
        self.palette_pic = Gtk.Picture()
        self.palette_pic.set_valign(Gtk.Align.CENTER)
        self.palette_pic.set_visible(False)
        self.meta_box.append(self.palette_pic)
        self.root.append(self.meta_box)

        self.hint_label = Gtk.Label()
        self.hint_label.add_css_class("hint")
        self.hint_label.set_margin_top(14)
        self.root.append(self.hint_label)

        # Feedback line: configuration problems, "Applying...", apply errors/notes
        self.status_label = Gtk.Label()
        self.status_label.add_css_class("status-banner")
        self.status_label.set_wrap(True)
        self.status_label.set_max_width_chars(70)
        self.status_label.set_justify(Gtk.Justification.CENTER)
        self.status_label.set_halign(Gtk.Align.CENTER)
        self.status_label.set_margin_top(16)
        self.status_label.set_visible(False)
        self.root.append(self.status_label)

        # Five persistent cards (offsets -2..2).
        for offset in OFFSETS:
            card = Gtk.Overlay()
            card.add_css_class("card-slot")
            card.set_overflow(Gtk.Overflow.HIDDEN)     # clips the picture to the rounded corners
            # An empty base child fixes the card's size at the requested one; the picture is
            # an overlay layer, which GTK does not count in the size (a texture would otherwise
            # impose its own 1120 px width).
            card.set_child(Gtk.Box())

            picture = Gtk.Picture()
            if hasattr(picture, "set_content_fit"):          # GTK >= 4.8
                picture.set_content_fit(Gtk.ContentFit.COVER)
            card.add_overlay(picture)

            note = Gtk.Label()
            note.add_css_class("card-note")
            note.set_halign(Gtk.Align.CENTER)
            note.set_valign(Gtk.Align.CENTER)
            note.set_visible(False)
            card.add_overlay(note)

            badge = Gtk.Label()
            badge.add_css_class("wall-badge")
            badge.set_halign(Gtk.Align.CENTER)
            badge.set_valign(Gtk.Align.END)
            badge.set_margin_bottom(14)
            badge.set_visible(False)
            card.add_overlay(badge)

            click = Gtk.GestureClick()
            click.connect("released", self.on_slot_clicked, offset)
            card.add_controller(click)

            card.set_visible(False)
            self.strip.put(card, 0, 0)
            self.slots.append({
                "offset": offset, "card": card, "picture": picture, "badge": badge,
                "note": note, "has_note": False, "role": None, "target_idx": None,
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

        # A click on the dimmed backdrop (outside every card) closes the overlay
        backdrop = Gtk.GestureClick()
        backdrop.connect("released", self.on_backdrop_clicked)
        self.outer.add_controller(backdrop)

        self.connect("map", self._on_map)

        if self.config.problems:
            shown = core.summarize_errors("\n".join(self.config.problems), hint="")
            self._set_status(shown, "warning" if self.profiles else "error")
        elif init.created:
            self._set_status(f"First launch: created {core.display_path(PROFILES_FILE)}\n"
                             "Add your profiles there (see the README).", "info")

        self.update_strip()

    # ------------------------------------------------------------------ #
    # Screen / layout
    # ------------------------------------------------------------------ #
    @staticmethod
    def _screen_size(monitor=None):
        try:
            if monitor is None:
                monitor = Gdk.Display.get_default().get_monitors().get_item(0)
            geo = monitor.get_geometry()
            return geo.width, geo.height
        except Exception:
            return 1920, 1080

    def _on_map(self, *_args):
        """Once the window exists, size the cards for the monitor it is really on."""
        try:
            surface = self.get_surface()
            monitor = Gdk.Display.get_default().get_monitor_at_surface(surface) if surface else None
        except Exception:
            monitor = None
        if monitor is None:
            return
        new_layout = core.layout_metrics(*self._screen_size(monitor))
        if new_layout != self._layout:
            self._layout = new_layout
            self.strip.set_size_request(new_layout.stage_width, new_layout.stage_height)
            self.update_strip()

    def _animations_enabled(self):
        if not self._animations:
            return False
        settings = Gtk.Settings.get_default()
        try:
            return bool(settings.get_property("gtk-enable-animations")) if settings else True
        except Exception:
            return True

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
        n = len(self.filtered)
        if not n:
            return
        self.selected_idx = (self.selected_idx + delta) % n
        self.update_strip(delta if n > 1 else 0)

    def jump_to(self, idx: int):
        n = len(self.filtered)
        if not n:
            return
        old = self.selected_idx
        self.selected_idx = max(0, min(idx, n - 1))
        delta = core.ring_delta(old, self.selected_idx, n)
        self.update_strip(delta if abs(delta) <= 2 else 0)     # far jumps just snap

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
        self._refresh_content()
        self._refresh_meta()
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
    # Palette of the selected wallpaper (computed in a worker, shown as swatches)
    # ------------------------------------------------------------------ #
    def _request_palette(self, wallpaper_path):
        key = str(wallpaper_path)
        if self._closed or key in self._palettes or key in self._palette_pending or key in self._unavailable:
            return
        self._palette_pending.add(key)
        try:
            future = self.executor.submit(core.palette_for, wallpaper_path)
        except RuntimeError:
            self._palette_pending.discard(key)
            return
        future.add_done_callback(lambda f, k=key: GLib.idle_add(self._on_palette_ready, k, f))

    def _on_palette_ready(self, key, future):
        self._palette_pending.discard(key)
        if self._closed or future.cancelled():
            return GLib.SOURCE_REMOVE
        texture, count = None, 0
        try:
            result = future.result()
            if result.png:
                texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(result.png))
                count = len(result.colors)
        except Exception:
            texture, count = None, 0
        self._palettes[key] = (texture, count)
        self._refresh_meta()
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #
    def update_strip(self, delta: int = 0):
        """Refresh everything after the selection or the filter changed.
        `delta` != 0 slides the cards from where they were; 0 just places them."""
        n = len(self.filtered)
        self._stop_animation()
        if n == 0:
            self.strip.set_visible(False)
            self.meta_box.set_visible(False)
            self.hint_label.set_visible(False)
            self.empty_label.set_label(
                "No matching themes" if self.profiles
                else f"No profile configured - add some to {core.display_path(PROFILES_FILE)}")
            self.empty_label.set_visible(True)
            return

        self.strip.set_visible(True)
        self.meta_box.set_visible(True)
        self.empty_label.set_visible(False)
        self.hint_label.set_label(HINT.format(pos=self.selected_idx + 1, n=n))
        self.hint_label.set_visible(True)

        self._refresh_content()
        self._refresh_meta()

        if delta and n > 1 and self._geo and self._animations_enabled():
            self._start_slide(delta)
        else:
            self._place_rest()
        self._prefetch()

    def _refresh_content(self):
        """Pictures, names and notes of the visible cards (no geometry here)."""
        n = len(self.filtered)
        if n == 0:
            return
        visible = set(core.visible_offsets(n))
        # Centre first, so its thumbnail is requested before the neighbours'
        for slot in sorted(self.slots, key=lambda s: abs(s["offset"])):
            offset = slot["offset"]
            if offset not in visible:
                slot["card"].set_visible(False)
                slot["target_idx"] = None
                continue
            idx = (self.selected_idx + offset) % n
            item = self.filtered[idx]
            slot["target_idx"] = idx
            slot["card"].set_visible(True)
            slot["picture"].set_paintable(self._texture_for(item["wallpaper_path"]))

            if offset == 0:
                path = item["wallpaper_path"]
                reason = self._unavailable.get(str(path)) if path else None
                slot["badge"].set_label(item["name"])
                slot["badge"].set_tooltip_text(reason or None)
                if path is None:
                    slot["note"].set_label("No wallpaper defined")
                    slot["has_note"] = True
                elif reason:
                    slot["note"].set_label("Wallpaper unavailable")
                    slot["has_note"] = True
                else:
                    slot["has_note"] = False
                self._sync_extras(slot)

    def _sync_extras(self, slot):
        """Name tag and note are only shown on the card that currently looks like the centre one."""
        centred = slot["offset"] == 0 and slot["role"] == "center"
        slot["badge"].set_visible(centred)
        slot["note"].set_visible(centred and slot["has_note"])

    def _refresh_meta(self):
        """Chips (mode, GTK, icons, VS Code), color palette and light/dark scheme of the selection."""
        if not self.filtered:
            return
        item = self.filtered[self.selected_idx]
        scheme = core.scheme_info(item.get("color_scheme"))

        for cls in ("scheme-dark", "scheme-light"):
            self.outer.remove_css_class(cls)
        dark = scheme.dark or not self._light_overlay
        self.outer.add_css_class("scheme-dark" if dark else "scheme-light")

        self._set_chip(self.chips["mode"], scheme.glyph, scheme.label)
        self._set_chip(self.chips["gtk"], "GTK", item.get("gtk_theme"))
        self._set_chip(self.chips["icons"], "Icons", item.get("icon_theme"))
        self._set_chip(self.chips["code"], "Code", item.get("vscode_theme"))

        path = item["wallpaper_path"]
        entry = self._palettes.get(str(path)) if path else None
        if entry and entry[0] is not None:
            texture, count = entry
            width = count * core.PALETTE_DOT + (count - 1) * core.PALETTE_GAP
            self.palette_pic.set_size_request(width, core.PALETTE_DOT)
            self.palette_pic.set_paintable(texture)
            self.palette_pic.set_visible(True)
        else:
            self.palette_pic.set_visible(False)
            if path is not None:
                self._request_palette(path)

    @staticmethod
    def _set_chip(label, prefix, value):
        if isinstance(value, str) and value.strip():
            label.set_markup(f"<span alpha='60%'>{_esc(prefix)}</span>  {_esc(value)}")
            label.remove_css_class("unset")
        else:
            label.set_markup(f"<span alpha='60%'>{_esc(prefix)}</span>  not set")
            label.add_css_class("unset")

    # ------------------------------------------------------------------ #
    # Geometry and sliding animation
    # ------------------------------------------------------------------ #
    def _role_for(self, geo):
        threshold = (self._layout.center_w + self._layout.side1_w) / 2
        return "center" if geo.w >= threshold else "side"

    def _apply_geometries(self, geos):
        for slot in self.slots:
            geo = geos.get(slot["offset"])
            if geo is None:
                continue
            card = slot["card"]
            self.strip.move(card, geo.x, geo.y)
            card.set_size_request(round(geo.w), round(geo.h))
            card.set_opacity(geo.opacity)
            self._geo[slot["offset"]] = geo
            role = self._role_for(geo)
            if role != slot["role"]:
                card.remove_css_class("card-center" if role == "side" else "card-side")
                card.add_css_class("card-center" if role == "center" else "card-side")
                slot["role"] = role
                self._sync_extras(slot)

    def _place_rest(self):
        n = len(self.filtered)
        self._apply_geometries({o: core.slot_geometry(self._layout, o) for o in core.visible_offsets(n)})

    def _start_slide(self, delta):
        n = len(self.filtered)
        self._anim_from = core.start_geometries(self._layout, n, delta, dict(self._geo))
        self._anim_t0 = None
        self._apply_geometries(self._anim_from)          # frame 0: cards still where they were
        self._tick_id = self.add_tick_callback(self._on_tick)

    def _on_tick(self, _widget, clock, *_args):
        if self._anim_from is None:
            self._tick_id = 0
            return GLib.SOURCE_REMOVE
        now_ms = clock.get_frame_time() / 1000.0
        if self._anim_t0 is None:
            self._anim_t0 = now_ms
        t = (now_ms - self._anim_t0) / core.SLIDE_DURATION_MS
        eased = core.ease_out_cubic(t)
        geos = {}
        for offset, start in self._anim_from.items():
            geos[offset] = core.lerp_geo(start, core.slot_geometry(self._layout, offset), eased)
        self._apply_geometries(geos)
        if t >= 1.0:
            self._anim_from = None
            self._tick_id = 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _stop_animation(self):
        if self._tick_id:
            self.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        self._anim_from = None

    # ------------------------------------------------------------------ #
    # Input
    # ------------------------------------------------------------------ #
    def on_slot_clicked(self, _gesture, _n_press, _x, _y, offset):
        if self._applying:
            return
        slot = next((s for s in self.slots if s["offset"] == offset), None)
        if not slot or slot["target_idx"] is None:
            return
        self.selected_idx = slot["target_idx"]
        self.update_strip(offset)
        if offset == 0:
            self.apply_current()

    def on_backdrop_clicked(self, _gesture, _n_press, x, y):
        if self._applying:
            return
        picked = self.outer.pick(x, y, Gtk.PickFlags.DEFAULT)
        if picked in (self.outer, self.root, self.strip):
            self.close_app()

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
