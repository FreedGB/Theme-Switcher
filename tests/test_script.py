"""Integration tests for script.sh.

gsettings and dconf are replaced by stubs that log their arguments, so the
tests run anywhere (no GNOME session, nothing on the real desktop is touched).
Requires `jq` and `python3` on PATH; skipped otherwise.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "script.sh"
sys.path.insert(0, str(ROOT))

import switcher_core  # noqa: E402

STUB = """#!/bin/sh
printf '%s\\n' "{name} $*" >> "$STUBLOG"
if [ -n "${{STUB_FAIL:-}}" ]; then
  case "$*" in *"$STUB_FAIL"*) echo "simulated failure" >&2; exit 1;; esac
fi
exit 0
"""


@unittest.skipUnless(shutil.which("jq") and shutil.which("python3"), "jq and python3 are required")
class ScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ts-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.log = self.tmp / "calls.log"
        self.bin.mkdir()
        (self.home / "Pictures/Wallpapers").mkdir(parents=True)
        (self.home / ".themes").mkdir()
        for name in ("gsettings", "dconf"):
            p = self.bin / name
            p.write_text(STUB.format(name=name))
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        (self.home / "Pictures/Wallpapers/my wall (1).jpg").write_bytes(b"x")
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "STUBLOG": str(self.log),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "XDG_DATA_DIRS": str(self.tmp / "empty-share"),
        }

    # -- helpers ---------------------------------------------------------- #
    def theme(self, name, gtk4=True, files=("gtk.css", "gtk-dark.css")):
        d = self.home / ".themes" / name
        (d / "gtk-3.0").mkdir(parents=True)
        if gtk4:
            (d / "gtk-4.0").mkdir()
            for f in files:
                (d / "gtk-4.0" / f).write_text(f"/* {name} {f} */")
        return d

    def icons(self, name):
        d = self.home / ".icons" / name
        d.mkdir(parents=True)
        (d / "index.theme").write_text("[Icon Theme]\nName=" + name)
        return d

    def profiles(self, *profiles, paths=None):
        data = {"paths": paths or {"wallpaper_dir": "~/Pictures/Wallpapers", "gtk_themes_dir": "~/.themes"},
                "profiles": list(profiles)}
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(json.dumps(data))

    def run_script(self, *args, extra_env=None):
        env = {**os.environ, **self.env, **(extra_env or {})}
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    @property
    def config_file(self):
        return self.home / ".config" / "theme-switcher" / "profiles.json"

    @property
    def gtk4(self):
        return self.home / ".config/gtk-4.0"

    # -- tests ------------------------------------------------------------ #
    def test_apply_ok(self):
        self.theme("ThemeA")
        self.icons("Papirus")
        self.profiles({"name": "A", "color_scheme": "prefer-dark", "wallpaper": "my wall (1).jpg",
                       "gtk_theme": "ThemeA", "icon_theme": "Papirus"})
        r = self.run_script("--apply", "A")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Applied profile: A", r.stdout)
        calls = self.calls()
        self.assertIn("gsettings set org.gnome.desktop.interface gtk-theme ThemeA", calls)
        self.assertIn("gsettings set org.gnome.desktop.interface icon-theme Papirus", calls)
        self.assertIn("gsettings set org.gnome.desktop.interface color-scheme prefer-dark", calls)
        self.assertTrue((self.gtk4 / "gtk.css").is_symlink())

    def test_wallpaper_uri_is_percent_encoded(self):
        self.profiles({"name": "A", "wallpaper": "my wall (1).jpg"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        uris = [c for c in self.calls() if "picture-uri " in c]
        self.assertEqual(len(uris), 1)
        self.assertTrue(uris[0].endswith("/Pictures/Wallpapers/my%20wall%20%281%29.jpg"), uris[0])
        self.assertTrue(uris[0].split()[-1].startswith("file:///"))
        self.assertTrue(any("picture-uri-dark" in c for c in self.calls()))

    def test_absolute_wallpaper_path(self):
        other = self.tmp / "elsewhere.jpg"
        other.write_bytes(b"x")
        self.profiles({"name": "A", "wallpaper": str(other)})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(c.endswith("/elsewhere.jpg") for c in self.calls()))

    def test_stale_gtk4_links_are_removed(self):
        """Theme without gtk-4.0 must not leave the previous theme's CSS behind."""
        self.theme("ThemeA")
        self.theme("ThemeB", gtk4=False)
        self.profiles({"name": "A", "gtk_theme": "ThemeA"}, {"name": "B", "gtk_theme": "ThemeB"})
        self.assertEqual(self.run_script("A").returncode, 0)
        self.assertTrue((self.gtk4 / "gtk.css").is_symlink())
        r = self.run_script("B")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.gtk4 / "gtk.css").exists() or (self.gtk4 / "gtk.css").is_symlink())
        self.assertFalse((self.gtk4 / "gtk-dark.css").is_symlink())

    def test_switching_themes_relinks(self):
        self.theme("ThemeA")
        self.theme("ThemeC", files=("gtk.css",))        # no gtk-dark.css
        self.profiles({"name": "A", "gtk_theme": "ThemeA"}, {"name": "C", "gtk_theme": "ThemeC"})
        self.run_script("A")
        self.run_script("C")
        self.assertIn("ThemeC", os.readlink(self.gtk4 / "gtk.css"))
        self.assertFalse((self.gtk4 / "gtk-dark.css").is_symlink(), "gtk-dark.css of ThemeA is stale")

    def test_user_gtk_css_is_backed_up_not_lost(self):
        self.theme("ThemeA")
        self.gtk4.mkdir(parents=True)
        (self.gtk4 / "gtk.css").write_text("MY OWN CSS")
        self.profiles({"name": "A", "gtk_theme": "ThemeA"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("moved to", r.stderr)
        self.assertEqual((self.gtk4 / "gtk.css.theme-switcher.bak").read_text(), "MY OWN CSS")
        self.assertTrue((self.gtk4 / "gtk.css").is_symlink())

    def test_foreign_symlink_is_backed_up_not_deleted(self):
        dotfiles = self.tmp / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "gtk.css").write_text("STOW")
        self.gtk4.mkdir(parents=True)
        (self.gtk4 / "gtk.css").symlink_to(dotfiles / "gtk.css")
        self.theme("ThemeA")
        self.profiles({"name": "A", "gtk_theme": "ThemeA"})
        self.assertEqual(self.run_script("A").returncode, 0)
        bak = self.gtk4 / "gtk.css.theme-switcher.bak"
        self.assertTrue(bak.is_symlink())
        self.assertEqual(bak.read_text(), "STOW")

    def test_missing_wallpaper_is_an_error_but_other_steps_run(self):
        self.theme("ThemeA")
        self.profiles({"name": "A", "gtk_theme": "ThemeA", "wallpaper": "nope.jpg"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 1)
        self.assertIn("wallpaper not found", r.stderr)
        self.assertIn("gsettings set org.gnome.desktop.interface gtk-theme ThemeA", self.calls())

    def test_gsettings_failure_is_reported(self):
        self.icons("Papirus")
        self.profiles({"name": "A", "icon_theme": "Papirus"})
        r = self.run_script("A", extra_env={"STUB_FAIL": "icon-theme"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("icon-theme failed", r.stderr)
        self.assertNotIn("applied with", r.stderr)        # the status line is on stdout, not an error
        self.assertIn("applied with 1 error(s)", r.stdout)
        self.assertNotIn("Applied profile: A", r.stdout)

    def test_theme_name_with_apostrophe(self):
        self.theme("Bob's Theme")
        self.profiles({"name": "Bob", "gtk_theme": "Bob's Theme"})
        r = self.run_script("Bob")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gsettings set org.gnome.desktop.interface gtk-theme Bob's Theme", self.calls())
        dconf = [c for c in self.calls() if c.startswith("dconf")]
        self.assertEqual(dconf, ["dconf write /org/gnome/shell/extensions/user-theme/name 'Bob\\'s Theme'"])

    def test_vscode_jsonc_comments_are_preserved(self):
        settings = self.home / ".config/Code/User/settings.json"
        settings.parent.mkdir(parents=True)
        original = '{\n  // my config\n  "editor.fontSize": 14,\n}\n'
        settings.write_text(original)
        self.profiles({"name": "A", "vscode_theme": "Dark+"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        new = settings.read_text()
        self.assertIn("// my config", new)
        self.assertIn('"workbench.colorTheme": "Dark+"', new)
        self.assertIn('"editor.fontSize": 14', new)
        self.assertEqual([p.name for p in settings.parent.iterdir()], ["settings.json"], "no leftover temp file")

    def test_vscode_unparsable_file_is_untouched_and_reported(self):
        settings = self.home / ".config/Code/User/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text("this is not json")
        self.profiles({"name": "A", "vscode_theme": "Dark+"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 1)
        self.assertIn("VS Code theme not applied", r.stderr)
        self.assertEqual(settings.read_text(), "this is not json")
        self.assertEqual([p.name for p in settings.parent.iterdir()], ["settings.json"])

    # -- cas rapportés après la première livraison ------------------------ #
    def test_missing_gtk_theme_keeps_previous_theme(self):
        """A theme that does not exist must not replace (or remove) the current one."""
        self.theme("ThemeA")
        self.icons("Papirus")
        self.profiles({"name": "A", "gtk_theme": "ThemeA"},
                      {"name": "Ghost", "gtk_theme": "NoSuchTheme", "icon_theme": "Papirus"})
        self.assertEqual(self.run_script("A").returncode, 0)
        self.log.unlink()
        before = os.readlink(self.gtk4 / "gtk.css")
        r = self.run_script("Ghost")
        self.assertEqual(r.returncode, 1)
        self.assertIn("GTK theme 'NoSuchTheme' not found", r.stderr)
        self.assertIn("current GTK theme was kept", r.stderr)
        calls = "\n".join(self.calls())
        self.assertNotIn("gtk-theme", calls)                 # gsettings untouched
        self.assertNotIn("NoSuchTheme", calls)               # nor the shell theme (dconf)
        self.assertEqual(os.readlink(self.gtk4 / "gtk.css"), before, "GTK4 links must stay")
        self.assertIn("icon-theme Papirus", calls)           # the other steps still ran

    def test_not_found_message_is_short_and_clean(self):
        """Regression: the message listed 10 folders, some as '/usr/share//themes'."""
        share = f"{self.tmp}/a/:{self.tmp}/b//:/usr/share/:/usr/share"
        self.profiles({"name": "Ghost", "gtk_theme": "NoSuchTheme"})
        r = self.run_script("Ghost", extra_env={"XDG_DATA_DIRS": share})
        self.assertEqual(r.returncode, 1)
        line = next(l for l in r.stderr.splitlines() if "NoSuchTheme" in l)
        self.assertNotIn("//", line)
        self.assertIn("searched: ~/.themes,", line)
        self.assertRegex(line, r"\+\d+ more\)")
        listed = line.split("searched: ")[1].split(")")[0].split(", ")
        self.assertLessEqual(len([x for x in listed if not x.startswith("+")]), 4)
        self.assertEqual(len(listed), len(set(listed)), "no duplicates")

    def test_builtin_gtk_theme_needs_no_directory(self):
        self.theme("ThemeA")
        self.profiles({"name": "A", "gtk_theme": "ThemeA"}, {"name": "Adw", "gtk_theme": "Adwaita-dark"})
        self.run_script("A")
        r = self.run_script("Adw")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gsettings set org.gnome.desktop.interface gtk-theme Adwaita-dark", self.calls())
        self.assertFalse((self.gtk4 / "gtk.css").is_symlink(), "libadwaita default look: links removed")

    def test_theme_in_xdg_data_dir_is_found(self):
        share = self.tmp / "empty-share" / "themes" / "SysTheme" / "gtk-4.0"
        share.mkdir(parents=True)
        (share / "gtk.css").write_text("x")
        self.profiles({"name": "S", "gtk_theme": "SysTheme"})
        r = self.run_script("S")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.gtk4 / "gtk.css").is_symlink())

    def test_missing_icon_theme_is_reported_and_not_applied(self):
        self.profiles({"name": "A", "icon_theme": "NoSuchIcons"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 1)
        self.assertIn("icon theme 'NoSuchIcons' not found", r.stderr)
        self.assertNotIn("icon-theme", "\n".join(self.calls()))

    def test_undefined_targets_are_reported_as_warnings(self):
        """Profile with only a GTK theme: the other four targets are named, none is silent."""
        self.theme("ThemeA")
        self.profiles({"name": "A", "gtk_theme": "ThemeA"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        for what in ("no wallpaper", "no icon_theme", "no vscode_theme"):
            self.assertIn(what, r.stderr)
        self.assertNotIn("no gtk_theme", r.stderr)
        self.assertIn("with 3 warning(s)", r.stdout)

    def test_profile_missing_only_the_wallpaper(self):
        """The reported case: everything is applied, and the missing wallpaper is announced."""
        self.theme("ThemeA")
        self.icons("Papirus")
        self.profiles({"name": "Antispiral", "gtk_theme": "ThemeA", "icon_theme": "Papirus",
                       "vscode_theme": "Dark+", "color_scheme": "prefer-dark"})
        r = self.run_script("Antispiral")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.strip().splitlines(),
                         ["Warning: this profile defines no wallpaper: the current wallpaper was kept"])
        self.assertFalse(any("picture-uri" in c for c in self.calls()), "wallpaper must not be touched")
        self.assertIn("gsettings set org.gnome.desktop.interface gtk-theme ThemeA", self.calls())

    def test_fully_defined_profile_has_no_warning(self):
        self.theme("ThemeA")
        self.icons("Papirus")
        self.profiles({"name": "A", "gtk_theme": "ThemeA", "icon_theme": "Papirus", "vscode_theme": "Dark+",
                       "wallpaper": "my wall (1).jpg"})
        r = self.run_script("A")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(r.stdout.strip(), "Applied profile: A")

    def test_unknown_profile(self):
        self.profiles({"name": "A"})
        r = self.run_script("--apply", "Nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found", r.stderr)

    def test_invalid_json_config(self):
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text("{ nope")
        r = self.run_script("--list")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not valid JSON", r.stderr)

    # -- configuration location and first run ------------------------------ #
    def test_first_run_creates_the_config_from_the_default(self):
        self.assertFalse(self.config_file.exists())
        r = self.run_script("--list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.config_file.read_text()),
                         json.loads((ROOT / "default_profiles.json").read_text()))
        self.assertIn("created", r.stderr)
        self.assertEqual(r.stdout, "", "the note goes to stderr so --list output stays clean")
        self.assertEqual([p.name for p in self.config_file.parent.iterdir()], ["profiles.json"], "no temp file left")

    def test_existing_config_is_never_overwritten(self):
        self.profiles({"name": "Mine"})
        before = self.config_file.read_text()
        r = self.run_script("--list")
        self.assertEqual(r.stdout.split(), ["Mine"])
        self.assertNotIn("created", r.stderr)
        self.assertEqual(self.config_file.read_text(), before)

    def test_existing_directory_without_file(self):
        self.config_file.parent.mkdir(parents=True)
        self.assertEqual(self.run_script("--list").returncode, 0)
        self.assertTrue(self.config_file.is_file())

    def test_missing_default_and_missing_config_is_a_clear_error(self):
        lone = self.tmp / "lone"
        lone.mkdir()
        shutil.copy(SCRIPT, lone / "script.sh")                 # no default_profiles.json next to it
        env = {**os.environ, **self.env}
        r = subprocess.run(["bash", str(lone / "script.sh"), "--list"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not found", r.stderr)

    def test_script_and_app_agree_on_the_config_path(self):
        cases = {
            "absolute": str(self.home / "xdg"),
            "empty": "",                                        # ignored: falls back to ~/.config
            "relative": "relative/dir",                         # invalid per the XDG spec: ignored
        }
        for label, value in cases.items():
            with self.subTest(label):
                shutil.rmtree(self.home / ".config" / "theme-switcher", ignore_errors=True)
                shutil.rmtree(self.home / "xdg", ignore_errors=True)
                with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": value}):
                    expected = switcher_core.config_path()
                r = self.run_script("--list", extra_env={"XDG_CONFIG_HOME": value})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(expected.is_file(), f"script did not create {expected}")

    def test_duplicate_names_warn_and_use_first(self):
        self.icons("First")
        self.icons("Second")
        self.profiles({"name": "A", "icon_theme": "First"}, {"name": "A", "icon_theme": "Second"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("2 profiles are named", r.stderr)
        self.assertIn("gsettings set org.gnome.desktop.interface icon-theme First", self.calls())

    def test_invalid_color_scheme(self):
        self.profiles({"name": "A", "color_scheme": "purple"})
        r = self.run_script("A")
        self.assertEqual(r.returncode, 1)
        self.assertIn("invalid color_scheme", r.stderr)

    def test_list_and_template(self):
        self.profiles({"name": "A"}, {"name": "B"})
        self.assertEqual(self.run_script("--list").stdout.split(), ["A", "B"])

    def test_option_without_argument(self):
        self.profiles({"name": "A"})
        self.assertEqual(self.run_script("--apply").returncode, 2)
        self.assertEqual(self.run_script("--bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
