"""Pure-Python logic of Theme Switcher (no GTK import, so it can be unit-tested).

Contents:
  * load_config()        - tolerant parsing/validation of profiles.json
  * filter_profiles()    - search filter
  * visible_offsets()    - which carousel slots to show (never the same profile twice)
  * get_thumb()          - thumbnail generation + persistent cache (XDG cache dir)
  * ScrollAccumulator    - turns raw scroll deltas into at most one step per gesture tick
  * summarize_errors()   - compact error text for the UI banner
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps

# Thumbnails are generated at 2x the logical card size (560x310) so they stay
# sharp on HiDPI screens; GTK downscales them for 1x screens.
THUMB_SIZE = (1120, 620)
THUMB_QUALITY = 90
CACHE_MAX_AGE_DAYS = 60
PLACEHOLDER_RGB = (49, 50, 68)

DEFAULT_WALLPAPER_DIR = "~/Pictures/Wallpapers"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
DEFAULT_UI = {"animations": True, "light_overlay": False}


APP_DIR_NAME = "theme-switcher"
DEFAULT_CONFIG_FILE = Path(__file__).resolve().parent / "default_profiles.json"

# Used only if default_profiles.json is missing or unreadable (broken install).
BUILTIN_DEFAULT_CONFIG = {
    "paths": {
        "wallpaper_dir": "~/Pictures/Wallpapers",
        "gtk_themes_dir": "~/.themes",
        "vscode_settings_file": "~/.config/Code/User/settings.json",
    },
    "ui": {"animations": True, "light_overlay": False},
    "profiles": [],
}


def config_path() -> Path:
    """User configuration file: $XDG_CONFIG_HOME/theme-switcher/profiles.json
    (~/.config/theme-switcher/profiles.json by default). script.sh computes the
    same path; tests/test_script.py checks that both agree."""
    base = os.environ.get("XDG_CONFIG_HOME", "")
    root = Path(base) if base and Path(base).is_absolute() else Path.home() / ".config"
    return root / APP_DIR_NAME / "profiles.json"


def display_path(p) -> str:
    """Path for messages: $HOME shown as ~."""
    s, home = str(p), str(Path.home())
    return "~" + s[len(home):] if s == home or s.startswith(home + os.sep) else s


@dataclass
class InitResult:
    created: bool = False     # the file did not exist and was just created
    source: str = ""          # what it was created from
    error: str = ""           # why it could not be created


def ensure_config(path=None, default=None) -> InitResult:
    """First launch: create the config directory and the config file from
    default_profiles.json. An existing file is never touched."""
    path = Path(path) if path else config_path()
    default = Path(default) if default else DEFAULT_CONFIG_FILE
    if path.exists():
        return InitResult()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = default.read_text(encoding="utf-8")
            json.loads(text)                       # never copy a broken template
            source = default.name
        except (OSError, ValueError):
            text = json.dumps(BUILTIN_DEFAULT_CONFIG, indent=2) + "\n"
            source = "built-in defaults"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)                      # atomic: no half-written config
        return InitResult(created=True, source=source)
    except OSError as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        return InitResult(error=f"Cannot create {display_path(path)}: {e.strerror or e}")


@dataclass
class Config:
    wallpaper_dir: Path
    profiles: list = field(default_factory=list)   # validated profile dicts
    problems: list = field(default_factory=list)   # human-readable messages
    ui: dict = field(default_factory=lambda: dict(DEFAULT_UI))


def resolve_wallpaper(wallpaper_dir: Path, wallpaper: str) -> Path | None:
    """Absolute path of a profile wallpaper (absolute and ~ paths are honoured,
    same rule as script.sh). Returns None when the profile has no wallpaper."""
    if not wallpaper:
        return None
    p = Path(wallpaper).expanduser()
    return p if p.is_absolute() else wallpaper_dir / p


def load_config(path: Path) -> Config:
    """Load profiles.json without ever raising: problems are reported in
    Config.problems and unusable profiles are skipped."""
    path = Path(path)
    cfg = Config(wallpaper_dir=Path(DEFAULT_WALLPAPER_DIR).expanduser())

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        cfg.problems.append(f"Configuration file not found: {path}")
        return cfg
    except OSError as e:
        cfg.problems.append(f"Cannot read {path}: {e.strerror or e}")
        return cfg

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        cfg.problems.append(f"{path.name} is not valid JSON (line {e.lineno}, column {e.colno}): {e.msg}")
        return cfg

    if not isinstance(data, dict):
        cfg.problems.append(f"{path.name}: the top-level value must be an object")
        return cfg

    paths = data.get("paths")
    if isinstance(paths, dict) and isinstance(paths.get("wallpaper_dir"), str) and paths["wallpaper_dir"].strip():
        cfg.wallpaper_dir = Path(paths["wallpaper_dir"]).expanduser()

    ui = data.get("ui")
    if ui is not None:
        if not isinstance(ui, dict):
            cfg.problems.append(f"{path.name}: 'ui' must be an object")
        else:
            for key in DEFAULT_UI:
                if key in ui:
                    if isinstance(ui[key], bool):
                        cfg.ui[key] = ui[key]
                    else:
                        cfg.problems.append(f"{path.name}: ui.{key} must be true or false (using {DEFAULT_UI[key]})")

    profiles = data.get("profiles", [])
    if not isinstance(profiles, list):
        cfg.problems.append(f"{path.name}: 'profiles' must be a list")
        return cfg

    seen = set()
    for i, p in enumerate(profiles, start=1):
        if not isinstance(p, dict):
            cfg.problems.append(f"Profile #{i} ignored: not an object")
            continue
        name = p.get("name")
        if not isinstance(name, str) or not name.strip():
            cfg.problems.append(f"Profile #{i} ignored: it has no name")
            continue
        if name in seen:
            cfg.problems.append(f"Profile '{name}' ignored: duplicate name (only the first one is used)")
            continue
        seen.add(name)

        wallpaper = p.get("wallpaper") if isinstance(p.get("wallpaper"), str) else ""
        item = dict(p)
        item["name"] = name
        item["wallpaper"] = wallpaper
        item["wallpaper_path"] = resolve_wallpaper(cfg.wallpaper_dir, wallpaper)
        cfg.profiles.append(item)

    return cfg


def filter_profiles(profiles: list, query: str) -> list:
    """Substring match on name, wallpaper filename or GTK theme (case-insensitive)."""
    q = (query or "").strip().lower()
    if not q:
        return list(profiles)

    def text(p, key):
        v = p.get(key, "")
        return v.lower() if isinstance(v, str) else ""

    return [p for p in profiles
            if q in text(p, "name") or q in text(p, "wallpaper") or q in text(p, "gtk_theme")]


# --------------------------------------------------------------------------- #
# Carousel
# --------------------------------------------------------------------------- #
def visible_offsets(n: int, radius: int = 2) -> range:
    """Offsets (relative to the selected card) to display for n profiles.

    Guarantees that two visible slots never point to the same profile, which
    the former `abs(offset) > n // 2` rule did for n == 2 and n == 4.
    """
    if n <= 0:
        return range(0)
    left = (n - 1) // 2
    right = n - 1 - left
    return range(-min(left, radius), min(right, radius) + 1)


class ScrollAccumulator:
    """Converts raw scroll deltas into discrete selection steps.

    * deltas accumulate until |sum| >= step (a smooth trackpad emits many tiny deltas)
    * after a step, further steps are ignored for `cooldown_ms` (kinetic tails)
    * a direction reversal restarts accumulation; reset() is called on scroll end
    """

    def __init__(self, step: float = 1.0, cooldown_ms: int = 150):
        self.step = step
        self.cooldown_ms = cooldown_ms
        self._acc = 0.0
        self._last_ms = None

    def reset(self) -> None:
        self._acc = 0.0

    def feed(self, delta: float, now_ms: float) -> int:
        """Return -1, 0 or +1: how many cards to move."""
        if delta == 0:
            return 0
        if self._acc and (delta > 0) != (self._acc > 0):
            self._acc = 0.0
        self._acc += delta
        if abs(self._acc) < self.step - 1e-9:      # tolerance: 10 x 0.1 == 0.9999999999999999
            return 0
        direction = 1 if self._acc > 0 else -1
        self._acc = 0.0
        if self._last_ms is not None and now_ms - self._last_ms < self.cooldown_ms:
            return 0
        self._last_ms = now_ms
        return direction


# --------------------------------------------------------------------------- #
# Adaptive layout, color scheme, animation (pure helpers)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Layout:
    """Logical pixel sizes of the five cards, derived from the screen size."""
    center_w: int
    center_h: int
    side1_w: int
    side1_h: int
    side2_w: int
    side2_h: int
    spacing: int

    @property
    def pitch(self) -> int:
        """Distance the strip moves when the selection changes by one card."""
        return round((self.center_w + self.side1_w) / 2) + self.spacing

    @property
    def strip_width(self) -> int:
        return self.center_w + 2 * self.side1_w + 2 * self.side2_w + 4 * self.spacing

    # GTK clips what is drawn outside a widget's allocation. The skew (6 deg) and the
    # drop shadows overflow the cards, so the strip gets a safety margin around it.
    @property
    def stage_width(self) -> int:
        return self.strip_width + 2 * STAGE_PAD_X

    @property
    def stage_height(self) -> int:
        return self.center_h + STAGE_PAD_TOP + STAGE_PAD_BOTTOM

    def size_for(self, offset: int) -> tuple:
        a = abs(offset)
        if a == 0:
            return self.center_w, self.center_h
        if a == 1:
            return self.side1_w, self.side1_h
        return self.side2_w, self.side2_h


STAGE_PAD_X = 56
STAGE_PAD_TOP = 28
STAGE_PAD_BOTTOM = 48

CARD_ASPECT = 310 / 560          # height / width of the centre card (16:9-ish wallpaper crop)


def layout_metrics(width: int, height: int) -> Layout:
    """Card sizes for a screen of width x height logical pixels.

    The centre card takes ~38 % of the width (bounded), never more than ~76 % of
    the height in width terms, so five cards + search + info always fit.
    Side cards are narrower *and* shorter, which gives a simple depth effect.
    """
    cw = max(440, min(980, round(0.38 * width)))
    cw = min(cw, round(0.76 * height))
    # never wider than what the screen can hold: stage = 1.92 * cw + 4 gaps + 2 side margins
    fit = int((width - 32 - 2 * STAGE_PAD_X - 4 * 18) / 1.92)
    cw = max(360, min(cw, fit))
    ch = round(cw * CARD_ASPECT)
    return Layout(
        center_w=cw, center_h=ch,
        side1_w=round(cw * 0.26), side1_h=round(ch * 0.90),
        side2_w=round(cw * 0.20), side2_h=round(ch * 0.80),
        spacing=18,
    )


@dataclass(frozen=True)
class SchemeInfo:
    key: str
    label: str
    glyph: str
    dark: bool


_SCHEMES = {
    "prefer-dark": SchemeInfo("prefer-dark", "Dark", "\u263e", True),
    "prefer-light": SchemeInfo("prefer-light", "Light", "\u2600", False),
    "default": SchemeInfo("default", "System", "\u25d0", False),
}


def scheme_info(color_scheme) -> SchemeInfo:
    """Describe a profile's color scheme. A profile without one gets
    'prefer-dark', exactly like script.sh does."""
    if color_scheme is None or color_scheme == "":
        return _SCHEMES["prefer-dark"]
    return _SCHEMES.get(color_scheme, _SCHEMES["default"])


SLIDE_DURATION_MS = 260


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


@dataclass(frozen=True)
class Geo:
    """Position and size of a card inside the stage (logical px, origin = top-left)."""
    x: float
    y: float
    w: float
    h: float
    opacity: float = 1.0


def _width_at(layout: Layout, distance: int) -> int:
    return layout.center_w if distance == 0 else layout.side1_w if distance == 1 else layout.side2_w


def slot_geometry(layout: Layout, offset: int) -> Geo:
    """Where the card at `offset` (0 = selected) sits. Offsets beyond +-2 are
    extrapolated (same size as +-2), used for cards sliding in from outside."""
    w, h = layout.size_for(offset)
    if offset == 0:
        left = -layout.center_w / 2
    elif offset > 0:
        left = layout.center_w / 2 + layout.spacing
        for j in range(1, offset):
            left += _width_at(layout, j) + layout.spacing
    else:
        right = -layout.center_w / 2 - layout.spacing
        for j in range(1, -offset):
            right -= _width_at(layout, j) + layout.spacing
        left = right - w
    return Geo(x=left + layout.stage_width / 2,
               y=STAGE_PAD_TOP + (layout.center_h - h) / 2, w=w, h=h)


def lerp_geo(a: Geo, b: Geo, t: float) -> Geo:
    t = max(0.0, min(1.0, t))
    mix = lambda p, q: p + (q - p) * t
    return Geo(mix(a.x, b.x), mix(a.y, b.y), mix(a.w, b.w), mix(a.h, b.h), mix(a.opacity, b.opacity))


def source_offset(offset: int, delta: int, n: int, visible) -> int:
    """Slot the item now shown at `offset` occupied before the selection moved
    by `delta` (accounting for the ring when there are only a few profiles)."""
    base = offset + delta
    if base in visible:
        return base
    for k in (1, -1, 2, -2):
        if base + k * n in visible:
            return base + k * n
    return base


def start_geometries(layout: Layout, n: int, delta: int, current: dict) -> dict:
    """Geometry each visible slot starts from when the selection moves by `delta`.

    `current` maps offset -> Geo as currently displayed (possibly mid-animation),
    so chained moves flow into each other. An item that comes from outside the
    visible range starts transparent at the extrapolated position."""
    visible = set(visible_offsets(n))
    out = {}
    for o in visible:
        src = source_offset(o, delta, n, visible)
        geo = current.get(src) or slot_geometry(layout, src)
        if src not in visible:
            geo = Geo(geo.x, geo.y, geo.w, geo.h, 0.0)
        out[o] = geo
    return out


def ring_delta(from_idx: int, to_idx: int, n: int) -> int:
    """Signed shortest step count between two indexes of a ring of n items."""
    if n <= 0:
        return 0
    d = (to_idx - from_idx) % n
    return d - n if d > n // 2 else d


# --------------------------------------------------------------------------- #
# color palette of a wallpaper
# --------------------------------------------------------------------------- #
def dominant_colors(image_path, n: int = 5, min_distance: float = 48.0) -> list:
    """Up to n visually distinct dominant colors, most frequent first."""
    with Image.open(image_path) as im:
        im = im.convert("RGB")
        im.thumbnail((96, 54))
        q = im.quantize(colors=14, method=Image.Quantize.MEDIANCUT)
        pal = q.getpalette() or []
        counts = sorted(q.getcolors() or [], reverse=True)
    colors = []
    for _count, idx in counts:
        rgb = tuple(pal[idx * 3: idx * 3 + 3])
        if len(rgb) < 3:
            continue
        if all(sum((a - b) ** 2 for a, b in zip(rgb, c)) ** 0.5 >= min_distance for c in colors):
            colors.append(rgb)
            if len(colors) == n:
                break
    return colors


PALETTE_DOT = 16     # logical px
PALETTE_GAP = 6


def palette_png(colors, dot: int = PALETTE_DOT, gap: int = PALETTE_GAP, scale: int = 2) -> bytes:
    """Row of anti-aliased round swatches as PNG bytes (rendered at `scale`x for HiDPI)."""
    import io
    from PIL import ImageDraw
    n = max(1, len(colors))
    w, h = n * dot + (n - 1) * gap, dot
    ss = 4                                           # supersampling for smooth edges
    big = Image.new("RGBA", (w * scale * ss, h * scale * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    for i, c in enumerate(colors):
        x0 = i * (dot + gap) * scale * ss
        box = (x0, 0, x0 + dot * scale * ss - 1, dot * scale * ss - 1)
        d.ellipse(box, fill=tuple(c) + (255,), outline=(255, 255, 255, 70), width=scale * ss)
    img = big.resize((w * scale, h * scale), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@dataclass
class PaletteResult:
    colors: list
    png: bytes          # empty when no wallpaper could be read


def palette_for(src) -> PaletteResult:
    """Worker entry point: palette of a wallpaper (via its cached thumbnail). Never raises."""
    if src is None:
        return PaletteResult([], b"")
    try:
        colors = dominant_colors(get_thumb(Path(src)))
        return PaletteResult(colors, palette_png(colors) if colors else b"")
    except Exception:
        return PaletteResult([], b"")


# --------------------------------------------------------------------------- #
# Thumbnails
# --------------------------------------------------------------------------- #
class ThumbError(Exception):
    """The wallpaper cannot be turned into a thumbnail (missing, unreadable...)."""


@dataclass
class ThumbResult:
    path: Path
    ok: bool            # False -> `path` is the grey placeholder
    error: str = ""


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "theme-switcher" / "thumbs"


def _ensure_cache_dir() -> Path:
    d = cache_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def thumb_key(src: Path, size=THUMB_SIZE) -> str:
    """Cache key: absolute path + mtime + size + thumb size.

    The full path is part of the key, so `forest.jpg` and `forest.png` can no
    longer share a thumbnail (the old key used only the file stem).
    """
    st = Path(src).stat()
    raw = f"{Path(src).absolute()}|{st.st_mtime_ns}|{st.st_size}|{size[0]}x{size[1]}"
    return hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()


def cached_thumb_path(src: Path | None, size=THUMB_SIZE) -> Path | None:
    """Fast, main-thread-safe lookup: the cached thumbnail if it already exists."""
    if src is None:
        return None
    try:
        out = cache_dir() / f"{thumb_key(src, size)}.jpg"
        return out if out.is_file() else None
    except OSError:
        return None


def placeholder_path(size=THUMB_SIZE) -> Path:
    d = _ensure_cache_dir()
    out = d / f"placeholder_{size[0]}x{size[1]}.jpg"
    if not out.exists():
        _atomic_save(Image.new("RGB", size, PLACEHOLDER_RGB), out)
    return out


def _atomic_save(img: Image.Image, out: Path) -> None:
    tmp = out.with_name(f"{out.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        img.save(tmp, format="JPEG", quality=THUMB_QUALITY)
        os.replace(tmp, out)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def get_thumb(src: Path, size=THUMB_SIZE) -> Path:
    """Return the cached JPEG thumbnail of `src`, creating it if needed.

    Thread-safe (writes are atomic) and meant to run in a worker thread.
    Raises ThumbError when the image cannot be read.
    """
    src = Path(src)
    if not src.is_file():
        raise ThumbError(f"wallpaper not found: {src}")
    try:
        d = _ensure_cache_dir()
        out = d / f"{thumb_key(src, size)}.jpg"
        if out.is_file():
            try:
                os.utime(out)            # keep recently used thumbnails out of prune_cache()
            except OSError:
                pass
            return out
        with Image.open(src) as img:
            img.draft("RGB", size)       # JPEG: decode at reduced scale (big speed-up on 4K)
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGB")
            fitted = ImageOps.fit(img, size, method=Image.Resampling.LANCZOS)
        _atomic_save(fitted, out)
        return out
    except ThumbError:
        raise
    except Exception as e:               # corrupt file, unsupported format, permissions, ...
        raise ThumbError(f"cannot read {src.name}: {e}") from e


def build_thumb_or_placeholder(src: Path | None, size=THUMB_SIZE) -> ThumbResult:
    """Worker entry point: never raises."""
    if src is None:
        return ThumbResult(placeholder_path(size), ok=False, error="no wallpaper defined")
    try:
        return ThumbResult(get_thumb(src, size), ok=True)
    except ThumbError as e:
        try:
            return ThumbResult(placeholder_path(size), ok=False, error=str(e))
        except OSError as e2:
            return ThumbResult(Path(), ok=False, error=f"{e}; {e2}")


def prune_cache(max_age_days: int = CACHE_MAX_AGE_DAYS) -> int:
    """Delete thumbnails not used for `max_age_days`. Returns how many were removed."""
    d = cache_dir()
    if not d.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for f in d.iterdir():
        try:
            if f.is_file() and not f.name.startswith("placeholder_") and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


# --------------------------------------------------------------------------- #
# Error reporting
# --------------------------------------------------------------------------- #
def summarize_errors(text: str, max_lines: int = 3,
                     hint: str = ", run script.sh from a terminal for details") -> str:
    """Compact, human-readable version of script.sh stderr for the UI banner."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return "The profile could not be applied (no details available)."
    # Errors first, then warnings, then anything else (stable order inside each group),
    # so that a real failure is never pushed out of view by a harmless notice.
    rank = lambda l: 0 if l.startswith("Error:") else 1 if l.startswith("Warning:") else 2
    lines.sort(key=rank)
    cleaned = []
    for l in lines:
        for prefix in ("Error: ", "Warning: "):
            if l.startswith(prefix):
                l = l[len(prefix):]
        cleaned.append(l)
    shown = cleaned[:max_lines]
    extra = len(cleaned) - len(shown)
    if extra > 0:
        shown.append(f"(+{extra} more{hint})")
    return "\n".join(shown)
