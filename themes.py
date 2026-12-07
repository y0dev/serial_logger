"""Console color themes: the window's background and text color, plus the
colors used for log levels (ERROR, WARN, INFO, SUCCESS, ...), markers,
--filter hits and notes, so they stay readable on the chosen background.

Only the console is themed; the log file is never colored.

How the window background is changed:
  - classic Windows console (conhost): the console color table is edited
    through the Windows API, the same thing the window's Properties dialog
    does, and the original table is put back on exit;
  - Windows Terminal and other terminals: the standard OSC 10/11 escape
    sequences set the default text/background colors, and OSC 110/111 reset
    them on exit.
"""
import ctypes
import os
import re
import sys
import threading
from dataclasses import dataclass, replace

from ansi import (
    ANSI_BRIGHT_GREEN,
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_YELLOW,
)

COLOR_NAMES = {
    "black": "#000000", "white": "#FFFFFF", "gray": "#808080", "grey": "#808080",
    "darkgray": "#303030", "darkgrey": "#303030", "navy": "#0B1E3A",
    "blue": "#0037DA", "green": "#0A3D0A", "teal": "#003C3C", "maroon": "#3A0B0B",
    "purple": "#2A0B3A", "brown": "#1A1000",
}
_HEX_RE = re.compile(r"#?([0-9a-fA-F]{6})")


def parse_color(value):
    """Return '#RRGGBB' for a hex color (#RRGGBB or RRGGBB) or a color name.
    Raises ValueError otherwise."""
    v = value.strip().lower()
    if v in COLOR_NAMES:
        return COLOR_NAMES[v]
    m = _HEX_RE.fullmatch(v)
    if not m:
        raise ValueError(f"invalid color {value!r}: use #RRGGBB or one of "
                         + ", ".join(sorted(COLOR_NAMES)))
    return "#" + m.group(1).upper()


def _rgb(color):
    h = color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _sgr(color, bold=False):
    """24-bit foreground color escape for '#RRGGBB'."""
    r, g, b = _rgb(color)
    return f"\033[{'1;' if bold else ''}38;2;{r};{g};{b}m"


@dataclass(frozen=True)
class Theme:
    name: str
    description: str
    background: str | None  # '#RRGGBB', or None to leave the window as it is
    foreground: str | None
    error: str     # escape sequences for each role
    warn: str
    info: str
    success: str
    debug: str     # DEBUG/TRACE, session banner, parsed keyword results
    marker: str
    filter: str    # --filter hits


def _theme(name, description, bg, fg, error, warn, info, success, debug, marker, filt):
    return Theme(name, description, bg, fg, _sgr(error, bold=True), _sgr(warn), _sgr(info),
                 _sgr(success), _sgr(debug), _sgr(marker, bold=True), _sgr(filt, bold=True))


THEMES = {t.name: t for t in (
    Theme("default", "terminal's own colors (no background change)", None, None,
          ANSI_RED, ANSI_YELLOW, ANSI_GREEN, ANSI_BRIGHT_GREEN, ANSI_DIM, ANSI_CYAN, ANSI_RED),
    _theme("dark", "charcoal background, soft text", "#1E1E1E", "#D4D4D4",
           "#F14C4C", "#E5C07B", "#6CCB5F", "#3FE0A0", "#8A8A8A", "#4FC1FF", "#FF5FD7"),
    _theme("light", "near-white background, dark text", "#FAFAFA", "#2B2B2B",
           "#C4122F", "#9A5B00", "#2E7D32", "#00796B", "#7A7A7A", "#0B61C4", "#AD1457"),
    _theme("navy", "deep blue background", "#0B1E3A", "#E0E6F0",
           "#FF6B6B", "#FFD166", "#7BD389", "#06D6A0", "#8899AA", "#74C0FC", "#FF8FC8"),
    _theme("green", "retro green-on-black", "#050A05", "#33FF66",
           "#FF5555", "#FFD75F", "#A8FF60", "#5FFFD7", "#1F9F3F", "#9AFFFF", "#FF87FF"),
    _theme("amber", "retro amber-on-black", "#140C00", "#FFB000",
           "#FF4D4D", "#FFE066", "#B8E986", "#7CFCC0", "#A87400", "#FFD8A8", "#FF8FD0"),
    _theme("high-contrast", "black background, maximum contrast", "#000000", "#FFFFFF",
           "#FF3030", "#FFFF00", "#00FF00", "#00FFFF", "#C0C0C0", "#3FA9FF", "#FF00FF"),
)}
DEFAULT_THEME = "default"


# --- window background -----------------------------------------------------

if sys.platform == "win32":
    from ctypes import wintypes

    class _COORD(ctypes.Structure):
        _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

    class _SMALL_RECT(ctypes.Structure):
        _fields_ = [("Left", wintypes.SHORT), ("Top", wintypes.SHORT),
                    ("Right", wintypes.SHORT), ("Bottom", wintypes.SHORT)]

    class _CSBI_EX(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.ULONG),
                    ("dwSize", _COORD),
                    ("dwCursorPosition", _COORD),
                    ("wAttributes", wintypes.WORD),
                    ("srWindow", _SMALL_RECT),
                    ("dwMaximumWindowSize", _COORD),
                    ("wPopupAttributes", wintypes.WORD),
                    ("bFullscreenSupported", wintypes.BOOL),
                    ("ColorTable", wintypes.DWORD * 16)]


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    for fn in (k32.GetConsoleScreenBufferInfoEx, k32.SetConsoleScreenBufferInfoEx):
        fn.restype = wintypes.BOOL
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_CSBI_EX)]
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    return k32, k32.GetStdHandle(wintypes.DWORD(-11 & 0xFFFFFFFF))  # STD_OUTPUT_HANDLE


def enable_vt():
    """Make the classic Windows console interpret ANSI escape sequences
    (Windows Terminal already does). Returns False if it couldn't."""
    if sys.platform != "win32":
        return True
    try:
        k32, h = _kernel32()
        mode = wintypes.DWORD()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k32.SetConsoleMode(h, mode.value | 0x0004))  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except (OSError, AttributeError):
        return False


def _colorref(color):
    r, g, b = _rgb(color)
    return r | (g << 8) | (b << 16)  # COLORREF is 0x00BBGGRR


class WindowColors:
    """Sets the window's default background/text colors and puts the original
    ones back on restore()."""

    def __init__(self, write=None):
        self._write = write or self._stdout_write
        self._saved_table = None   # conhost: the color table before our first change
        self._vt_changed = False   # other terminals: OSC 10/11 were sent
        self._lock = threading.Lock()

    @staticmethod
    def _stdout_write(s):
        sys.stdout.write(s)
        sys.stdout.flush()

    @staticmethod
    def _conhost():
        """(kernel32, handle, info) for a classic Windows console, else None."""
        if sys.platform != "win32" or os.environ.get("WT_SESSION"):
            return None
        k32, h = _kernel32()
        info = _CSBI_EX()
        info.cbSize = ctypes.sizeof(_CSBI_EX)
        if not h or not k32.GetConsoleScreenBufferInfoEx(h, ctypes.byref(info)):
            return None
        return k32, h, info

    @staticmethod
    def _set_info(k32, h, info):
        # Set...InfoEx treats srWindow as exclusive but Get... reports it
        # inclusive; without this the window shrinks a row/column each call.
        info.srWindow.Right += 1
        info.srWindow.Bottom += 1
        return k32.SetConsoleScreenBufferInfoEx(h, ctypes.byref(info))

    def apply(self, background, foreground):
        """Set the window colors ('#RRGGBB' or None to keep). Returns None on
        success or the reason it failed."""
        if not background and not foreground:
            self.restore()
            return None
        with self._lock:
            con = self._conhost()
            if con:
                k32, h, info = con
                if self._saved_table is None:
                    self._saved_table = list(info.ColorTable)
                else:  # start from the original so a theme switch doesn't stack
                    for i, c in enumerate(self._saved_table):
                        info.ColorTable[i] = c
                fg_i, bg_i = info.wAttributes & 0x0F, (info.wAttributes >> 4) & 0x0F
                if background:
                    info.ColorTable[bg_i] = _colorref(background)
                if foreground:
                    info.ColorTable[fg_i] = _colorref(foreground)
                if not self._set_info(k32, h, info):
                    return f"couldn't set the console colors (error {ctypes.get_last_error()})"
                return None
            seq = "\033]111\033\\\033]110\033\\" if self._vt_changed else ""
            if background:
                r, g, b = _rgb(background)
                seq += f"\033]11;rgb:{r:02x}/{g:02x}/{b:02x}\033\\"
            if foreground:
                r, g, b = _rgb(foreground)
                seq += f"\033]10;rgb:{r:02x}/{g:02x}/{b:02x}\033\\"
            self._write(seq)
            self._vt_changed = True
            return None

    def restore(self):
        """Put the window's original colors back (no-op if never changed)."""
        with self._lock:
            table, self._saved_table = self._saved_table, None
            vt, self._vt_changed = self._vt_changed, False
            if table is not None:
                con = self._conhost()
                if con:
                    k32, h, info = con
                    for i, c in enumerate(table):
                        info.ColorTable[i] = c
                    self._set_info(k32, h, info)
            if vt:
                self._write("\033]111\033\\\033]110\033\\")


# --- the active theme ------------------------------------------------------

WINDOW = WindowColors()
_state = {"theme": THEMES[DEFAULT_THEME], "enabled": False}


def current():
    """The active Theme (its colors are what the console output uses)."""
    return _state["theme"]


def use_theme(name, background=None, window=None):
    """Switch to the named theme, optionally overriding its background.
    Returns None on success, else the reason it wasn't applied.

    Line colors always switch; the window background is only touched when
    color output is enabled (see start()).
    """
    theme = THEMES.get(name.strip().lower())
    if theme is None:
        return f"unknown theme {name!r}; choose from {', '.join(THEMES)}"
    if background:
        theme = replace(theme, background=background)
    _state["theme"] = theme
    if not _state["enabled"]:
        return None
    return (window or WINDOW).apply(theme.background, theme.foreground)


def start(name, background=None):
    """Turn console theming on (called once when color output is enabled)."""
    enable_vt()
    _state["enabled"] = True
    return use_theme(name, background)


def stop():
    """Put the window's colors back and go back to the default theme."""
    WINDOW.restore()
    _state["enabled"] = False
    _state["theme"] = THEMES[DEFAULT_THEME]


def handle_theme_command(arg):
    """Handle '/theme [name]' typed while logging (console only)."""
    arg = arg.strip()
    if not arg:
        cur = current().name
        print("Themes: " + ", ".join(f"[{n}]" if n == cur else n for n in THEMES))
        return
    if not _state["enabled"]:
        print("Colors are off (--no-color or redirected output); theme unchanged.")
        return
    if arg.lower() not in THEMES:
        print(f"Unknown theme {arg!r}; choose from {', '.join(THEMES)}")
        return
    err = use_theme(arg)
    print(f"Theme: {current().name}" + (f" (window colors not changed: {err})" if err else ""))
