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
@dataclass
class Config:
    wallpaper_dir: Path
    profiles: list = field(default_factory=list)   # validated profile dicts
    problems: list = field(default_factory=list)   # human-readable messages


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
