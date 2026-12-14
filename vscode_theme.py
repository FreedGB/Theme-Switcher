#!/usr/bin/env python3
"""Set "workbench.colorTheme" in a VS Code settings.json, safely.

VS Code's settings.json is JSONC (comments and trailing commas are allowed),
which `jq` cannot parse. Instead of parsing + re-serialising the file (which
would drop every comment), this script scans it and edits only the one value:

  * comments, formatting and trailing commas are preserved;
  * a commented-out key or a nested key with the same name is never touched;
  * the file is replaced atomically (temp file + rename), and if settings.json
    is a symlink (dotfile managers) the link is kept and its target is edited;
  * on any problem the file is left untouched and the exit code is non-zero.

Usage: vscode_theme.py <settings.json> <theme name>
"""
import json
import os
import sys
import tempfile

KEY = "workbench.colorTheme"


class JsoncError(Exception):
    pass


def tokenize(text):
    """Yield (kind, start, end) for strings, punctuation and other tokens,
    skipping whitespace and comments. kind: 'str' | 'punct' | 'other'."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n\ufeff":
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j + 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j == -1:
                raise JsoncError("unterminated /* comment")
            i = j + 2
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise JsoncError("unterminated string")
            yield ("str", i, j + 1)
            i = j + 1
        elif c in "{}[]:,":
            yield ("punct", i, i + 1)
            i += 1
        else:
            j = i
            while j < n and text[j] not in " \t\r\n\ufeff{}[]:,\"/":
                j += 1
            if j == i:                      # a lone '/' that starts no comment
                raise JsoncError(f"unexpected character {c!r}")
            yield ("other", i, j)
            i = j


def set_color_theme(text, theme):
    """Return `text` with workbench.colorTheme set to `theme`."""
    value = json.dumps(theme, ensure_ascii=False)
    toks = list(tokenize(text))

    if not toks:                                           # empty file
        return '{\n  "%s": %s\n}\n' % (KEY, value)
    if toks[0][0] != "punct" or text[toks[0][1]] != "{":
        raise JsoncError("the top-level value is not an object")

    # Walk the tokens; depth 1 == keys of the top-level object.
    depth = 0
    for idx, (kind, s, e) in enumerate(toks):
        if kind == "punct" and text[s] in "{[":
            depth += 1
        elif kind == "punct" and text[s] in "}]":
            depth -= 1
        elif kind == "str" and depth == 1:
            nxt = toks[idx + 1] if idx + 1 < len(toks) else None
            is_key = nxt is not None and nxt[0] == "punct" and text[nxt[1]] == ":"
            try:
                name = json.loads(text[s:e]) if is_key else None
            except ValueError as exc:
                raise JsoncError(f"invalid string at offset {s}: {exc}")
            if is_key and name == KEY:
                val = toks[idx + 2] if idx + 2 < len(toks) else None
                if val is None or val[0] != "str":
                    raise JsoncError(f'"{KEY}" exists but its value is not a string')
                return text[:val[1]] + value + text[val[2]:]

    # Key absent: insert right after the opening brace.
    open_end = toks[0][2]
    has_members = len(toks) > 1 and not (toks[1][0] == "punct" and text[toks[1][1]] == "}")
    if has_members:
        # Reuse the indentation of the first existing member when there is one.
        first_start = toks[1][1]
        line_start = text.rfind("\n", 0, first_start) + 1
        indent = text[line_start:first_start]
        if indent.strip() or "\n" not in text[open_end:first_start]:
            indent = "  "
        insertion = f'\n{indent}"{KEY}": {value},'
    else:
        insertion = f'\n  "{KEY}": {value}\n'
    return text[:open_end] + insertion + text[open_end:]


def atomic_write(path, text):
    real = os.path.realpath(path)                  # follow symlinks (stow & co.)
    directory = os.path.dirname(real)
    fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        try:
            os.chmod(tmp, os.stat(real).st_mode & 0o777)
        except FileNotFoundError:
            pass
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def main(argv):
    if len(argv) != 3:
        print("usage: vscode_theme.py <settings.json> <theme name>", file=sys.stderr)
        return 2
    path, theme = argv[1], argv[2]
    try:
        try:
            with open(path, "r", encoding="utf-8", newline="") as f:
                text = f.read()
        except FileNotFoundError:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            text = ""
        new = set_color_theme(text, theme)
        if new != text:
            atomic_write(path, new)
    except JsoncError as e:
        print(f"cannot edit {path}: {e}; file left untouched", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"cannot write {path}: {e.strerror or e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
