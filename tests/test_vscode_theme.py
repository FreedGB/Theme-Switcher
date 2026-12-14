import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import vscode_theme as v  # noqa: E402


_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)


def strip_jsonc(text):
    """Test helper: drop comments (string-aware) and trailing commas so that
    the standard json module can check the result is still valid."""
    text = _TOKEN.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", text)
    return re.sub(r",(\s*[}\]])", r"\1", text)


class SetColorThemeTests(unittest.TestCase):
    def check(self, text, theme="Dark+"):
        out = v.set_color_theme(text, theme)
        data = json.loads(strip_jsonc(out))          # result must stay valid JSONC
        self.assertEqual(data["workbench.colorTheme"], theme)
        return out, data

    def test_empty_file(self):
        out, data = self.check("")
        self.assertEqual(data, {"workbench.colorTheme": "Dark+"})

    def test_empty_object(self):
        self.check("{}")
        self.check("{\n}\n")

    def test_insert_keeps_comments_and_members(self):
        src = '{\n  // my config\n  "editor.fontSize": 14, /* inline */\n  "files.autoSave": "off",\n}\n'
        out, data = self.check(src)
        self.assertIn("// my config", out)
        self.assertIn("/* inline */", out)
        self.assertEqual(data["editor.fontSize"], 14)
        self.assertIn('\n  "workbench.colorTheme": "Dark+",', out)     # indentation reused

    def test_insert_single_line_object(self):
        out, data = self.check('{ "a": 1 }')
        self.assertEqual(data["a"], 1)

    def test_replace_existing_value_only(self):
        src = '{\n  "workbench.colorTheme": "Old",\n  "x": 1 // keep\n}\n'
        out, data = self.check(src, "New Theme")
        self.assertEqual(out, src.replace('"Old"', '"New Theme"'))

    def test_commented_out_key_is_ignored(self):
        src = '{\n  // "workbench.colorTheme": "Commented",\n  "a": 1\n}\n'
        out, data = self.check(src)
        self.assertIn('// "workbench.colorTheme": "Commented",', out)

    def test_nested_key_is_not_touched(self):
        src = '{\n  "[python]": { "workbench.colorTheme": "Nested" },\n  "a": 1\n}\n'
        out, data = self.check(src)
        self.assertEqual(data["[python]"]["workbench.colorTheme"], "Nested")

    def test_string_value_equal_to_key_is_not_a_key(self):
        src = '{ "note": "workbench.colorTheme", "a": 1 }'
        out, data = self.check(src)
        self.assertEqual(data["note"], "workbench.colorTheme")

    def test_special_characters_are_escaped(self):
        out, data = self.check("{}", 'Quote " and \\ backslash, é 日本')
        self.assertEqual(data["workbench.colorTheme"], 'Quote " and \\ backslash, é 日本')

    def test_url_in_string_is_not_a_comment(self):
        src = '{ "http.proxy": "http://example.com/x" }'
        out, data = self.check(src)
        self.assertEqual(data["http.proxy"], "http://example.com/x")

    def test_bom_and_crlf_preserved(self):
        src = '\ufeff{\r\n  "a": 1\r\n}\r\n'
        out = v.set_color_theme(src, "T")
        self.assertTrue(out.startswith("\ufeff{"))
        self.assertIn('"a": 1\r\n}', out)

    def test_errors(self):
        for bad in ("this is not json", "[1, 2]", '{ "a": "unterminated }', "{ /* open"):
            with self.assertRaises(v.JsoncError, msg=bad):
                v.set_color_theme(bad, "T")

    def test_non_string_existing_value(self):
        with self.assertRaises(v.JsoncError):
            v.set_color_theme('{ "workbench.colorTheme": 3 }', "T")


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "vscode_theme.py"), *args],
                              capture_output=True, text=True)

    def test_creates_missing_file_and_directory(self):
        target = self.dir / "new/dir/settings.json"
        self.assertEqual(self.run_cli(str(target), "T").returncode, 0)
        self.assertEqual(json.loads(target.read_text())["workbench.colorTheme"], "T")

    def test_symlink_is_kept_and_target_edited(self):
        real = self.dir / "dotfiles.json"
        real.write_text('{\n  // c\n  "a": 1\n}\n')
        link = self.dir / "settings.json"
        link.symlink_to(real)
        self.assertEqual(self.run_cli(str(link), "T").returncode, 0)
        self.assertTrue(link.is_symlink())
        self.assertIn('"workbench.colorTheme": "T"', real.read_text())

    def test_permissions_preserved(self):
        f = self.dir / "settings.json"
        f.write_text("{}")
        f.chmod(0o600)
        self.run_cli(str(f), "T")
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_invalid_file_untouched(self):
        f = self.dir / "settings.json"
        f.write_text("garbage")
        r = self.run_cli(str(f), "T")
        self.assertEqual(r.returncode, 1)
        self.assertIn("left untouched", r.stderr)
        self.assertEqual(f.read_text(), "garbage")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["settings.json"])

    def test_unchanged_file_is_not_rewritten(self):
        f = self.dir / "settings.json"
        f.write_text('{ "workbench.colorTheme": "T" }')
        before = f.stat().st_mtime_ns
        self.assertEqual(self.run_cli(str(f), "T").returncode, 0)
        self.assertEqual(f.stat().st_mtime_ns, before)

    def test_usage(self):
        self.assertEqual(self.run_cli().returncode, 2)


if __name__ == "__main__":
    unittest.main()
