import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

import switcher_core as core  # noqa: E402


class TmpMixin:
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp = Path(self.tmpdir.name)
        # keep the real ~/.cache untouched
        self._old_xdg = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(self.tmp / "cache")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old_xdg is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self._old_xdg

    def write_cfg(self, data, name="profiles.json"):
        p = self.tmp / name
        p.write_text(data if isinstance(data, str) else json.dumps(data))
        return p

    def image(self, name, size=(800, 450), color=(200, 0, 0), fmt=None):
        p = self.tmp / name
        Image.new("RGB", size, color).save(p, format=fmt)
        return p


class ConfigTests(TmpMixin, unittest.TestCase):
    def test_repository_default_config_loads_without_error(self):
        cfg = core.load_config(ROOT / "default_profiles.json")
        self.assertEqual(cfg.profiles, [])
        self.assertEqual(cfg.problems, [])

    def test_missing_file(self):
        cfg = core.load_config(self.tmp / "nope.json")
        self.assertEqual(cfg.profiles, [])
        self.assertIn("not found", cfg.problems[0])

    def test_invalid_json(self):
        cfg = core.load_config(self.write_cfg("{ nope"))
        self.assertEqual(cfg.profiles, [])
        self.assertIn("not valid JSON", cfg.problems[0])

    def test_wrong_types(self):
        for data in ([], {"profiles": "x"}, {"profiles": [1, None, "a"]}):
            cfg = core.load_config(self.write_cfg(data))
            self.assertEqual(cfg.profiles, [])
            self.assertTrue(cfg.problems)

    def test_empty_template_profile_is_skipped_not_fatal(self):
        """The old template shipped one profile with every field empty."""
        cfg = core.load_config(self.write_cfg({"profiles": [{"name": "", "wallpaper": ""}]}))
        self.assertEqual(cfg.profiles, [])
        self.assertIn("no name", cfg.problems[0])

    def test_duplicates_keep_first(self):
        cfg = core.load_config(self.write_cfg({"profiles": [
            {"name": "A", "wallpaper": "1.jpg"}, {"name": "A", "wallpaper": "2.jpg"}]}))
        self.assertEqual([p["wallpaper"] for p in cfg.profiles], ["1.jpg"])
        self.assertIn("duplicate", cfg.problems[0])

    def test_wallpaper_paths(self):
        cfg = core.load_config(self.write_cfg({
            "paths": {"wallpaper_dir": str(self.tmp / "w")},
            "profiles": [{"name": "rel", "wallpaper": "a.jpg"},
                         {"name": "abs", "wallpaper": "/x/y.png"},
                         {"name": "none"}]}))
        by = {p["name"]: p["wallpaper_path"] for p in cfg.profiles}
        self.assertEqual(by["rel"], self.tmp / "w" / "a.jpg")
        self.assertEqual(by["abs"], Path("/x/y.png"))
        self.assertIsNone(by["none"])

    def test_tilde_expansion(self):
        cfg = core.load_config(self.write_cfg({"paths": {"wallpaper_dir": "~/W"}, "profiles": []}))
        self.assertEqual(cfg.wallpaper_dir, Path.home() / "W")

    def test_filter(self):
        ps = [{"name": "Green Forest", "wallpaper": "f.jpg", "gtk_theme": "Orchis"},
              {"name": "Night", "wallpaper": "n.png", "gtk_theme": "Nordic"},
              {"name": "Odd", "wallpaper": 5, "gtk_theme": None}]
        self.assertEqual(len(core.filter_profiles(ps, "")), 3)
        self.assertEqual([p["name"] for p in core.filter_profiles(ps, " FOREST ")], ["Green Forest"])
        self.assertEqual([p["name"] for p in core.filter_profiles(ps, "nordic")], ["Night"])
        self.assertEqual(core.filter_profiles(ps, "zzz"), [])


class CarouselTests(unittest.TestCase):
    def test_never_shows_the_same_profile_twice(self):
        for n in range(1, 30):
            for sel in range(n):
                offs = list(core.visible_offsets(n))
                idx = [(sel + o) % n for o in offs]
                self.assertEqual(len(idx), len(set(idx)), f"n={n} sel={sel}")
                self.assertIn(0, offs)
                self.assertEqual(len(offs), min(n, 5))

    def test_expected_layouts(self):
        self.assertEqual(list(core.visible_offsets(0)), [])
        self.assertEqual(list(core.visible_offsets(1)), [0])
        self.assertEqual(list(core.visible_offsets(2)), [0, 1])          # was [-1, 0, 1]: duplicate
        self.assertEqual(list(core.visible_offsets(3)), [-1, 0, 1])
        self.assertEqual(list(core.visible_offsets(4)), [-1, 0, 1, 2])   # was 5 slots: duplicate
        self.assertEqual(list(core.visible_offsets(5)), [-2, -1, 0, 1, 2])
        self.assertEqual(list(core.visible_offsets(50)), [-2, -1, 0, 1, 2])


class ScrollTests(unittest.TestCase):
    def test_mouse_wheel_one_notch_one_step(self):
        s = core.ScrollAccumulator()
        self.assertEqual(s.feed(1.0, 0), 1)
        self.assertEqual(s.feed(-1.0, 1000), -1)

    def test_trackpad_small_deltas_accumulate(self):
        # slow, gentle swipe: 0.1 every 100 ms -> exactly one step per second of travel
        s = core.ScrollAccumulator(step=1.0, cooldown_ms=150)
        steps = [s.feed(0.1, t * 100) for t in range(50)]
        self.assertEqual(sum(steps), 5)
        self.assertEqual(steps[:9], [0] * 9)          # nothing happens until the delta adds up
        self.assertEqual(steps[9], 1)

    def test_fast_swipe_is_rate_limited(self):
        # violent swipe: +0.5 every 8 ms for 1.6 s must not run through the whole list
        s = core.ScrollAccumulator(step=1.0, cooldown_ms=150)
        moves = [t * 8 for t in range(200) if s.feed(0.5, t * 8)]
        self.assertGreaterEqual(len(moves), 1)
        self.assertLessEqual(len(moves), 1 + 1600 // 150)
        self.assertTrue(all(b - a >= 150 for a, b in zip(moves, moves[1:])), moves)

    def test_cooldown_swallows_kinetic_tail(self):
        s = core.ScrollAccumulator(step=1.0, cooldown_ms=150)
        self.assertEqual(s.feed(2.0, 0), 1)
        self.assertEqual(s.feed(2.0, 50), 0)
        self.assertEqual(s.feed(2.0, 100), 0)
        self.assertEqual(s.feed(2.0, 200), 1)

    def test_direction_reversal_and_reset(self):
        s = core.ScrollAccumulator()
        s.feed(0.9, 0)
        self.assertEqual(s.feed(-0.2, 10), 0)       # reversal drops the +0.9 leftover
        s.feed(0.9, 20)
        s.reset()
        self.assertEqual(s.feed(0.2, 30), 0)

    def test_zero_delta(self):
        self.assertEqual(core.ScrollAccumulator().feed(0, 0), 0)


class ThumbTests(TmpMixin, unittest.TestCase):
    def test_creates_jpeg_in_xdg_cache_with_right_size(self):
        src = self.image("a.png", (3000, 1000))
        out = core.get_thumb(src)
        self.assertTrue(str(out).startswith(str(self.tmp / "cache" / "theme-switcher" / "thumbs")))
        with Image.open(out) as im:
            self.assertEqual(im.size, core.THUMB_SIZE)
            self.assertEqual(im.format, "JPEG")
        self.assertEqual(out.parent.stat().st_mode & 0o777, 0o700)

    def test_same_stem_different_extension_do_not_collide(self):
        a = self.image("forest.jpg", color=(200, 0, 0))
        b = self.image("forest.png", color=(0, 0, 200))
        os.utime(a, (1700000000, 1700000000))
        os.utime(b, (1700000000, 1700000000))
        ta, tb = core.get_thumb(a), core.get_thumb(b)
        self.assertNotEqual(ta, tb)
        with Image.open(tb) as im:
            r, g, bl = im.getpixel((10, 10))
        self.assertGreater(bl, 150)
        self.assertLess(r, 60)

    def test_cache_hit_and_invalidation_on_change(self):
        src = self.image("a.png")
        first = core.get_thumb(src)
        self.assertEqual(core.cached_thumb_path(src), first)
        self.assertEqual(core.get_thumb(src), first)
        time.sleep(0.01)
        Image.new("RGB", (800, 450), (0, 255, 0)).save(src)
        os.utime(src, None)
        self.assertIsNone(core.cached_thumb_path(src))
        self.assertNotEqual(core.get_thumb(src), first)

    def test_exif_orientation_is_applied(self):
        src = self.tmp / "rot.jpg"
        im = Image.new("RGB", (400, 200), (255, 255, 255))
        im.paste((255, 0, 0), (0, 0, 200, 200))                # left half red
        exif = Image.Exif()
        exif[0x0112] = 6                                        # rotate 90° CW when displayed
        im.save(src, exif=exif)
        out = core.get_thumb(src, size=(200, 200))
        with Image.open(out) as t:
            top, bottom = t.getpixel((100, 10)), t.getpixel((100, 190))
        self.assertGreater(top[0] - top[1], 100, "red half should now be on top")
        self.assertLess(bottom[0] - bottom[1], 60)

    def test_errors_are_reported_not_raised_by_worker_entry_point(self):
        missing = core.build_thumb_or_placeholder(self.tmp / "missing.jpg")
        self.assertFalse(missing.ok)
        self.assertTrue(missing.path.is_file())
        self.assertIn("not found", missing.error)

        directory = core.build_thumb_or_placeholder(self.tmp)            # the old template crash
        self.assertFalse(directory.ok)

        corrupt = self.tmp / "bad.jpg"
        corrupt.write_bytes(b"not an image")
        res = core.build_thumb_or_placeholder(corrupt)
        self.assertFalse(res.ok)
        self.assertTrue(res.path.is_file())

        none = core.build_thumb_or_placeholder(None)
        self.assertFalse(none.ok)

    def test_get_thumb_raises_thumberror(self):
        with self.assertRaises(core.ThumbError):
            core.get_thumb(self.tmp / "missing.jpg")

    def test_parallel_generation_is_safe(self):
        src = self.image("big.png", (2000, 1200))
        results, errors = [], []

        def work():
            try:
                results.append(core.get_thumb(src))
            except Exception as e:                 # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(results)), 1)
        leftovers = [p for p in results[0].parent.iterdir() if p.suffix == ".tmp"]
        self.assertEqual(leftovers, [])
        with Image.open(results[0]) as im:
            im.load()

    def test_prune_removes_only_old_thumbnails(self):
        old = core.get_thumb(self.image("old.png"))
        new = core.get_thumb(self.image("new.png", color=(0, 9, 0)))
        placeholder = core.placeholder_path()
        ancient = time.time() - 90 * 86400
        for f in (old, placeholder):
            os.utime(f, (ancient, ancient))
        self.assertEqual(core.prune_cache(60), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(placeholder.exists())

    def test_cache_hit_refreshes_mtime(self):
        out = core.get_thumb(self.image("a.png"))
        ancient = time.time() - 90 * 86400
        os.utime(out, (ancient, ancient))
        core.get_thumb(self.tmp / "a.png")
        self.assertEqual(core.prune_cache(60), 0)


class LayoutTests(unittest.TestCase):
    def test_strip_always_fits_the_screen(self):
        for w, h in [(1024, 768), (1280, 720), (1366, 768), (1600, 900), (1920, 1080),
                     (2560, 1440), (3440, 1440), (3840, 2160), (5120, 1440)]:
            lay = core.layout_metrics(w, h)
            self.assertLessEqual(lay.stage_width + 24, w, f"{w}x{h}")
            self.assertLessEqual(lay.stage_height + 260, h, f"{w}x{h}: room for search, info, hint, banner")

    def test_proportions(self):
        lay = core.layout_metrics(1920, 1080)
        self.assertAlmostEqual(lay.center_h / lay.center_w, 310 / 560, delta=0.01)
        self.assertGreater(lay.center_w, lay.side1_w)
        self.assertGreater(lay.side1_w, lay.side2_w)
        self.assertGreater(lay.center_h, lay.side1_h)
        self.assertGreater(lay.side1_h, lay.side2_h)
        self.assertGreaterEqual(lay.side2_w, 80, "side cards must stay recognisable (old design: 68 px)")

    def test_bounded_on_huge_and_tiny_screens(self):
        self.assertEqual(core.layout_metrics(8000, 4000).center_w, 980)
        self.assertGreaterEqual(core.layout_metrics(600, 400).center_w, 360)

    def test_size_for_and_pitch(self):
        lay = core.layout_metrics(1920, 1080)
        self.assertEqual(lay.size_for(0), (lay.center_w, lay.center_h))
        self.assertEqual(lay.size_for(-1), lay.size_for(1))
        self.assertEqual(lay.size_for(2), (lay.side2_w, lay.side2_h))
        self.assertEqual(lay.pitch, round((lay.center_w + lay.side1_w) / 2) + lay.spacing)


class SchemeTests(unittest.TestCase):
    def test_mapping(self):
        self.assertTrue(core.scheme_info("prefer-dark").dark)
        self.assertFalse(core.scheme_info("prefer-light").dark)
        self.assertFalse(core.scheme_info("default").dark)
        self.assertEqual(core.scheme_info("default").label, "System")

    def test_missing_or_unknown(self):
        self.assertEqual(core.scheme_info(None).key, "prefer-dark")      # same default as script.sh
        self.assertEqual(core.scheme_info("").key, "prefer-dark")
        self.assertEqual(core.scheme_info("weird").key, "default")


class AnimationTests(unittest.TestCase):
    lay = core.layout_metrics(1920, 1080)

    def test_easing(self):
        self.assertEqual(core.ease_out_cubic(0), 0)
        self.assertEqual(core.ease_out_cubic(1), 1)
        self.assertEqual(core.ease_out_cubic(5), 1)
        self.assertEqual(core.ease_out_cubic(-1), 0)
        vals = [core.ease_out_cubic(t / 20) for t in range(21)]
        self.assertEqual(vals, sorted(vals))
        self.assertGreater(core.ease_out_cubic(0.5), 0.5, "ease-out: fast start")

    def test_geometry_is_contiguous_and_symmetric(self):
        L = self.lay
        geos = {o: core.slot_geometry(L, o) for o in range(-3, 4)}
        for o in range(-3, 3):
            self.assertAlmostEqual(geos[o].x + geos[o].w + L.spacing, geos[o + 1].x, delta=0.01, msg=f"gap at {o}")
        for o in range(1, 4):
            self.assertAlmostEqual(geos[o].x + geos[o].w / 2 - L.stage_width / 2,
                                   -(geos[-o].x + geos[-o].w / 2 - L.stage_width / 2), delta=0.01)

    def test_strip_extent_matches_layout(self):
        L = self.lay
        g2, gm2 = core.slot_geometry(L, 2), core.slot_geometry(L, -2)
        self.assertAlmostEqual(gm2.x, core.STAGE_PAD_X, delta=0.01)
        self.assertAlmostEqual(g2.x + g2.w, L.stage_width - core.STAGE_PAD_X, delta=0.01)
        self.assertEqual(L.stage_width, L.strip_width + 2 * core.STAGE_PAD_X)

    def test_overflow_margin_covers_skew_and_shadow(self):
        """Cards are skewed by 6 deg: the top/bottom edge moves by tan(6 deg) * h / 2."""
        import math
        L = self.lay
        skew = math.tan(math.radians(6)) * L.center_h / 2
        self.assertGreater(core.STAGE_PAD_X, skew + 20)
        self.assertGreaterEqual(core.STAGE_PAD_BOTTOM, 40)

    def test_cards_are_vertically_centred(self):
        L = self.lay
        for o in range(-2, 3):
            g = core.slot_geometry(L, o)
            self.assertAlmostEqual((g.y - core.STAGE_PAD_TOP) * 2 + g.h, L.center_h, delta=0.01)
        self.assertEqual(core.slot_geometry(L, 0).y, core.STAGE_PAD_TOP)

    def test_lerp(self):
        a, b = core.Geo(0, 0, 100, 50, 0.0), core.Geo(100, 20, 300, 150, 1.0)
        self.assertEqual(core.lerp_geo(a, b, 0), a)
        self.assertEqual(core.lerp_geo(a, b, 1), b)
        self.assertEqual(core.lerp_geo(a, b, 0.5), core.Geo(50, 10, 200, 100, 0.5))
        self.assertEqual(core.lerp_geo(a, b, 9), b)

    def test_source_offset(self):
        vis = set(core.visible_offsets(10))
        self.assertEqual(core.source_offset(0, 1, 10, vis), 1)       # the new centre was the right neighbour
        self.assertEqual(core.source_offset(0, -1, 10, vis), -1)
        self.assertEqual(core.source_offset(2, 1, 10, vis), 3)       # came from outside (extrapolated)
        v2 = set(core.visible_offsets(2))                             # {0, 1}
        self.assertEqual(core.source_offset(1, 1, 2, v2), 0)          # ring: wraps to the other card
        self.assertEqual(core.source_offset(0, 1, 2, v2), 1)

    def test_start_geometries_move_forward(self):
        L, n = self.lay, 10
        start = core.start_geometries(L, n, +1, {})
        # the new centre card starts where the old right neighbour was, and is fully visible
        self.assertEqual(start[0], core.slot_geometry(L, 1))
        self.assertEqual(start[-2], core.slot_geometry(L, -1))
        # the far-right card comes from outside the strip: transparent, at the extrapolated spot
        self.assertEqual(start[2].opacity, 0.0)
        self.assertEqual((start[2].x, start[2].w), (core.slot_geometry(L, 3).x, core.slot_geometry(L, 3).w))

    def test_start_geometries_move_backward(self):
        L = self.lay
        start = core.start_geometries(L, 10, -1, {})
        self.assertEqual(start[0], core.slot_geometry(L, -1))
        self.assertEqual(start[-2].opacity, 0.0)

    def test_chained_move_starts_from_the_live_geometry(self):
        L = self.lay
        live = {o: core.lerp_geo(core.slot_geometry(L, o + 1), core.slot_geometry(L, o), 0.5) for o in range(-2, 3)}
        start = core.start_geometries(L, 10, +1, live)
        self.assertEqual(start[0], live[1], "item continues from where it currently is, no snap")

    def test_small_rings_never_start_from_nowhere(self):
        L = self.lay
        for n in (2, 3, 4):
            for delta in (-1, 1):
                start = core.start_geometries(L, n, delta, {})
                self.assertEqual(set(start), set(core.visible_offsets(n)))
                for o, g in start.items():
                    self.assertTrue(0.0 <= g.opacity <= 1.0)

    def test_ring_delta(self):
        self.assertEqual(core.ring_delta(0, 1, 10), 1)
        self.assertEqual(core.ring_delta(0, 9, 10), -1)
        self.assertEqual(core.ring_delta(3, 0, 10), -3)
        self.assertEqual(core.ring_delta(0, 5, 10), 5)
        self.assertEqual(core.ring_delta(0, 0, 10), 0)
        self.assertEqual(core.ring_delta(0, 3, 0), 0)


class PaletteTests(TmpMixin, unittest.TestCase):
    def two_tone(self):
        im = Image.new("RGB", (400, 225), (200, 30, 30))
        im.paste((20, 40, 200), (0, 0, 200, 225))
        p = self.tmp / "two.png"
        im.save(p)
        return p

    def test_dominant_colors_finds_both_tones(self):
        colors = core.dominant_colors(self.two_tone(), n=5)
        self.assertEqual(len(colors), 2)
        reds = [c for c in colors if c[0] > 150 and c[2] < 80]
        blues = [c for c in colors if c[2] > 150 and c[0] < 80]
        self.assertTrue(reds and blues, colors)

    def test_similar_colors_are_merged(self):
        p = self.tmp / "flat.png"
        Image.new("RGB", (200, 100), (10, 10, 10)).save(p)
        self.assertEqual(len(core.dominant_colors(p)), 1)

    def test_palette_png_is_a_valid_transparent_image(self):
        import io
        png = core.palette_png([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        im = Image.open(io.BytesIO(png))
        self.assertEqual(im.mode, "RGBA")
        self.assertEqual(im.size, ((3 * 16 + 2 * 6) * 2, 16 * 2))
        self.assertEqual(im.getpixel((0, 0))[3], 0, "corner outside the circle is transparent")
        self.assertEqual(im.getpixel((16, 16))[:3], (255, 0, 0))

    def test_palette_for_never_raises(self):
        ok = core.palette_for(self.two_tone())
        self.assertEqual(len(ok.colors), 2)
        self.assertTrue(ok.png.startswith(b"\x89PNG"))
        for bad in (None, self.tmp / "missing.jpg", self.tmp):
            r = core.palette_for(bad)
            self.assertEqual((r.colors, r.png), ([], b""))


class UiConfigTests(TmpMixin, unittest.TestCase):
    def test_defaults(self):
        cfg = core.load_config(self.write_cfg({"profiles": []}))
        self.assertEqual(cfg.ui, {"animations": True, "light_overlay": False})

    def test_overrides(self):
        cfg = core.load_config(self.write_cfg({"ui": {"light_overlay": False, "animations": False}, "profiles": []}))
        self.assertEqual(cfg.ui, {"animations": False, "light_overlay": False})
        self.assertEqual(cfg.problems, [])

    def test_invalid_values_fall_back_and_are_reported(self):
        cfg = core.load_config(self.write_cfg({"ui": {"light_overlay": "yes", "animations": False}, "profiles": []}))
        self.assertEqual(cfg.ui, {"animations": False, "light_overlay": False})
        self.assertIn("ui.light_overlay", cfg.problems[0])
        cfg = core.load_config(self.write_cfg({"ui": 3, "profiles": []}))
        self.assertEqual(cfg.ui, core.DEFAULT_UI)
        self.assertIn("'ui' must be an object", cfg.problems[0])

    def test_removed_overlay_option_is_ignored_silently(self):
        """Configs written for the previous version (windowed mode) must keep working."""
        cfg = core.load_config(self.write_cfg({"ui": {"overlay": False, "animations": True}, "profiles": []}))
        self.assertEqual(cfg.ui, {"animations": True, "light_overlay": False})
        self.assertEqual(cfg.problems, [])

    def test_instances_do_not_share_the_defaults(self):
        a = core.load_config(self.write_cfg({"ui": {"light_overlay": True}, "profiles": []}))
        b = core.load_config(self.write_cfg({"profiles": []}))
        self.assertTrue(b.ui["light_overlay"] != a.ui["light_overlay"])
        self.assertFalse(core.DEFAULT_UI["light_overlay"])


class ConfigLocationTests(TmpMixin, unittest.TestCase):
    def with_env(self, **env):
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_honours_xdg_config_home(self):
        self.with_env(XDG_CONFIG_HOME=str(self.tmp / "cfg"))
        self.assertEqual(core.config_path(), self.tmp / "cfg" / "theme-switcher" / "profiles.json")

    def test_falls_back_to_dot_config(self):
        for bad in ("", "relative/path"):
            self.with_env(XDG_CONFIG_HOME=bad, HOME=str(self.tmp))
            self.assertEqual(core.config_path(), self.tmp / ".config" / "theme-switcher" / "profiles.json", bad)

    def test_display_path(self):
        self.with_env(HOME=str(self.tmp))
        self.assertEqual(core.display_path(self.tmp / ".config" / "x"), "~/.config/x")
        self.assertEqual(core.display_path(self.tmp), "~")
        self.assertEqual(core.display_path(Path("/etc/x")), "/etc/x")
        self.assertEqual(core.display_path(Path(str(self.tmp) + "-other/x")), str(self.tmp) + "-other/x")


class ConfigInitTests(TmpMixin, unittest.TestCase):
    def default(self, text='{"profiles": []}'):
        p = self.tmp / "default.json"
        p.write_text(text)
        return p

    def test_creates_directory_and_file_from_the_default(self):
        target = self.tmp / "a" / "b" / "profiles.json"
        r = core.ensure_config(target, self.default('{"profiles": [{"name": "X"}]}'))
        self.assertTrue(r.created)
        self.assertEqual((r.source, r.error), ("default.json", ""))
        self.assertEqual(json.loads(target.read_text())["profiles"][0]["name"], "X")
        self.assertEqual([p.name for p in target.parent.iterdir()], ["profiles.json"], "no temp file left")

    def test_existing_file_is_never_touched(self):
        target = self.write_cfg("MY PROFILES, NOT EVEN JSON")
        r = core.ensure_config(target, self.default())
        self.assertFalse(r.created)
        self.assertEqual(target.read_text(), "MY PROFILES, NOT EVEN JSON")

    def test_existing_directory_without_file(self):
        (self.tmp / "d").mkdir()
        r = core.ensure_config(self.tmp / "d" / "profiles.json", self.default())
        self.assertTrue(r.created)

    def test_broken_or_missing_default_falls_back_to_builtin(self):
        for label, default in (("missing", self.tmp / "nope.json"), ("invalid", self.default("{ nope"))):
            target = self.tmp / label / "profiles.json"
            r = core.ensure_config(target, default)
            self.assertTrue(r.created, label)
            self.assertEqual(r.source, "built-in defaults")
            cfg = core.load_config(target)
            self.assertEqual((cfg.profiles, cfg.problems), ([], []))

    def test_unwritable_location_reports_an_error(self):
        blocker = self.tmp / "file"
        blocker.write_text("x")                                   # a file where a directory is needed
        r = core.ensure_config(blocker / "sub" / "profiles.json", self.default())
        self.assertFalse(r.created)
        self.assertIn("Cannot create", r.error)

    def test_repository_default_is_what_gets_installed(self):
        target = self.tmp / "profiles.json"
        r = core.ensure_config(target)                            # real default_profiles.json
        self.assertEqual(r.source, "default_profiles.json")
        self.assertEqual(json.loads(target.read_text()), json.loads((ROOT / "default_profiles.json").read_text()))

    def test_builtin_default_matches_the_shipped_default(self):
        self.assertEqual(core.BUILTIN_DEFAULT_CONFIG, json.loads((ROOT / "default_profiles.json").read_text()))


class ErrorSummaryTests(unittest.TestCase):
    def test_strips_prefixes_and_truncates(self):
        text = "Error: a\nWarning: b\n\nError: c\nError: d\nError: e\n"
        s = core.summarize_errors(text, max_lines=3)
        self.assertEqual(s.splitlines()[:3], ["a", "c", "d"])      # errors first, then warnings
        self.assertIn("+2 more", s.splitlines()[3])

    def test_errors_are_shown_before_warnings(self):
        text = "Warning: no gtk_theme\nWarning: no icon_theme\nWarning: no vscode_theme\nError: wallpaper not found: x.jpg\n"
        s = core.summarize_errors(text, max_lines=3)
        self.assertEqual(s.splitlines()[0], "wallpaper not found: x.jpg")
        self.assertEqual(s.splitlines()[1:3], ["no gtk_theme", "no icon_theme"])

    def test_custom_hint(self):
        s = core.summarize_errors("a\nb\nc\nd", max_lines=3, hint="")
        self.assertEqual(s.splitlines()[-1], "(+1 more)")

    def test_empty(self):
        self.assertIn("no details", core.summarize_errors(""))
        self.assertIn("no details", core.summarize_errors(None))


if __name__ == "__main__":
    unittest.main()
