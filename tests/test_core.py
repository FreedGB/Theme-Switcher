import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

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
    def test_repository_template_loads_without_error(self):
        cfg = core.load_config(ROOT / "profiles.json")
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
