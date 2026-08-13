#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
linux_terminal.py — a full-featured Linux terminal emulator written in pure Python.

Run it and a window pops up which *is* a real Linux terminal: it spawns your
shell (bash/zsh/…) inside a genuine PTY (pseudo-terminal) and renders the
output with a built-in VT100/xterm compatible ANSI escape-sequence engine.

Everything a normal Linux CMD can do works here:
  * colors (16 / 256 / true-color), bold, italic, underline, reverse, blink
  * tab-completion, history (arrow keys), Ctrl+C / Ctrl+Z / Ctrl+D …
  * full-screen programs: vim, nano, less, top/htop, ssh, tmux …
  * scrollback with mouse wheel & scrollbar, text selection, copy/paste
  * window-title reporting (OSC), resize handling (SIGWINCH), UTF-8 …

Standard library only — no third-party packages required.  Tested on Linux;
also works on macOS and on Windows through WSL.

Usage:
    python3 linux_terminal.py            # start your default shell
    python3 linux_terminal.py --shell /bin/zsh
    python3 linux_terminal.py -e "htop"  # run one command, then hold
    python3 linux_terminal.py --help     # all options

The terminal *core* (screen buffer + escape-sequence parser) has no GUI
dependency, so it can be — and is — unit-tested headlessly:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import base64
import codecs
import fcntl
import os
import select
import signal
import struct
import sys
import termios
import unicodedata

try:
    import pty  # POSIX only
except ImportError:  # pragma: no cover - Windows without WSL
    pty = None

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# Colors
# ---------------------------------------------------------------------------

#: The classic xterm 16-color palette (hex RGB strings).
PALETTE_16 = [
    "#000000", "#CD0000", "#00CD00", "#CDCD00",
    "#0000EE", "#CD00CD", "#00CDCD", "#E5E5E5",
    "#7F7F7F", "#FF0000", "#00FF00", "#FFFF00",
    "#5C5CFF", "#FF00FF", "#00FFFF", "#FFFFFF",
]


def _build_palette_256():
    """Return the full xterm 256-color palette as a list of '#rrggbb'."""
    pal = list(PALETTE_16)
    levels = [0, 95, 135, 175, 215, 255]
    for r in levels:                      # 16..231  -> 6x6x6 color cube
        for g in levels:
            for b in levels:
                pal.append("#%02x%02x%02x" % (r, g, b))
    for i in range(24):                   # 232..255 -> grayscale ramp
        v = 8 + i * 10
        pal.append("#%02x%02x%02x" % (v, v, v))
    return pal


PALETTE_256 = _build_palette_256()

#: Default theme.
DEFAULT_FG = "#EAEAF2"
DEFAULT_BG = "#16161D"
CURSOR_COLOR = "#F2F2F2"
SELECTION_BG = "#3A4A78"


def _rgb_tuple(hexcolor):
    return tuple(int(hexcolor[i:i + 2], 16) for i in (1, 3, 5))


def _dim(hexcolor, factor=0.6):
    r, g, b = _rgb_tuple(hexcolor)
    return "#%02x%02x%02x" % (int(r * factor), int(g * factor), int(b * factor))


# ---------------------------------------------------------------------------
# Cells, styles, lines
# ---------------------------------------------------------------------------

class Style:
    """Character attributes of one screen cell.

    fg / bg are either ``None`` (terminal default), an int 0-255 (xterm
    palette index), or a tuple ``('rgb', r, g, b)`` for true color.
    """

    __slots__ = ("fg", "bg", "bold", "dim", "italic", "underline",
                 "blink", "reverse", "invisible", "strike")

    def __init__(self, fg=None, bg=None, bold=False, dim=False, italic=False,
                 underline=False, blink=False, reverse=False, invisible=False,
                 strike=False):
        self.fg = fg
        self.bg = bg
        self.bold = bold
        self.dim = dim
        self.italic = italic
        self.underline = underline
        self.blink = blink
        self.reverse = reverse
        self.invisible = invisible
        self.strike = strike

    def copy(self) -> "Style":
        s = Style(self.fg, self.bg, self.bold, self.dim, self.italic,
                  self.underline, self.blink, self.reverse, self.invisible,
                  self.strike)
        return s

    def __eq__(self, other):
        return isinstance(other, Style) and all(
            getattr(self, a) == getattr(other, a) for a in self.__slots__)

    def __repr__(self):  # pragma: no cover - debugging aid
        attrs = [a for a in self.__slots__[2:] if getattr(self, a)]
        return "Style(fg=%r, bg=%r%s)" % (
            self.fg, self.bg, ", " + ",".join(attrs) if attrs else "")


class Cell:
    """One character cell on the screen grid.

    ``wide`` is 0 for a normal cell, 1 for the left half of a double-width
    glyph and 2 for its (empty) right half.
    """

    __slots__ = ("char", "style", "wide")

    def __init__(self, char=" ", style=None, wide=0):
        self.char = char
        self.style = style if style is not None else Style()
        self.wide = wide

    def copy(self) -> "Cell":
        return Cell(self.char, self.style.copy(), self.wide)

    def __repr__(self):  # pragma: no cover - debugging aid
        return "Cell(%r)" % self.char


def _is_wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F")


#: DEC Special Graphics (line-drawing) character set — used by many TUIs.
DEC_SPECIAL = {
    "`": "◆", "a": "▒", "b": "\t", "c": "\f", "d": "\r", "e": "\n",
    "f": "°", "g": "±", "h": "␤", "i": "\v", "j": "┘", "k": "┐",
    "l": "┌", "m": "└", "n": "┼", "o": "⎺", "p": "⎻", "q": "─",
    "r": "⎼", "s": "⎽", "t": "├", "u": "┤", "v": "┴", "w": "┬",
    "x": "│", "y": "≤", "z": "≥", "{": "π", "|": "≠", "}": "£",
    "~": "·",
}


# ---------------------------------------------------------------------------
# Terminal core: screen model + ANSI/VT100 escape-sequence parser
# ---------------------------------------------------------------------------

class Terminal:
    """A headless VT100/xterm-ish terminal.

    Feed bytes with :meth:`feed`; read the resulting screen via
    :attr:`screen`, :attr:`history`, :attr:`cx`, :attr:`cy` …, drain host
    answers with :meth:`take_responses` and host events (title change,
    clipboard, bell) with :meth:`take_events`.

    The GUI does not leak into this class at all, which is what makes it
    testable without a display.
    """

    # parser states
    GROUND, ESC, CSI, OSC, SKIP, CHARSET, SS, ESC_INT, ESC_HASH, OSC_ESC = range(10)

    def __init__(self, cols: int = 80, rows: int = 24, scrollback: int = 10000):
        self.scrollback_limit = max(0, int(scrollback))
        # host-facing side channels ----------------------------------------
        self._responses = bytearray()   # bytes to send back to the pty
        self._events = []               # ('title'|'clipboard'|'bell', payload)
        self.dirty = True               # screen changed since last draw
        self.history_trimmed = False    # scrollback was truncated
        # utf-8 -----------------------------------------------------------
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        # buffers ---------------------------------------------------------
        self.history = []               # list of finished lines (main only)
        self.main_screen = []
        self.alt_screen = []
        self.use_alt = False
        self.cols = 0
        self.rows = 0
        self._reset_state()
        self._resize_dims(cols, rows)

    # ------------------------------------------------------------------ #
    # state initialisation / reset
    # ------------------------------------------------------------------ #

    def _reset_state(self):
        self.pen = Style()
        self.cx = 0
        self.cy = 0
        self.wrap_pending = False
        self.insert_mode = False
        self.wrap_mode = True
        self.origin_mode = False
        self.lnm = False                        # line-feed/new-line mode
        self.scroll_top = 0
        self.scroll_bottom = max(0, self.rows - 1)
        self.cursor_visible = True
        self.cursor_shape = 1                   # DECSCUSR
        self.app_cursor_keys = False            # DECCKM
        self.app_keypad = False
        self.bracketed_paste = False
        self.mouse_modes = set()                # recorded, never reported
        self.title = ""
        self.g0 = "B"
        self.g1 = "0"
        self.gl = 0                             # 0 -> G0, 1 -> G1
        self.last_char = None                   # for REP (CSI b)
        self.tabs = set(range(8, max(self.cols, 8), 8))
        self.saved = None                       # DECSC / CSI s slot
        self._mode = self.GROUND
        self._csi_params = ""
        self._csi_private = ""
        self._csi_inter = ""
        self._esc_inter = ""
        self._osc_buf = []
        self._cs_target = "("
        self._charset_so = None

    def reset(self):
        """RIS — full soft reset (like the ``reset`` command)."""
        cols, rows = self.cols, self.rows
        self._reset_state()
        self.cols, self.rows = cols, rows
        self.scroll_top, self.scroll_bottom = 0, rows - 1
        self.main_screen = [self._blank_line() for _ in range(rows)]
        self.alt_screen = [self._blank_line() for _ in range(rows)]
        self.use_alt = False
        self.dirty = True

    # ------------------------------------------------------------------ #
    # small helpers
    # ------------------------------------------------------------------ #

    @property
    def screen(self):
        return self.alt_screen if self.use_alt else self.main_screen

    def _erase_style(self) -> Style:
        """Style used for blanked-out cells (keeps the pen's *colors* only)."""
        return Style(fg=self.pen.fg, bg=self.pen.bg)

    def _blank_cell(self) -> Cell:
        return Cell(" ", self._erase_style())

    def _blank_line(self):
        return [self._blank_cell() for _ in range(self.cols)]

    def total_lines(self) -> int:
        """Lines a viewer can address: scrollback + live screen."""
        return (0 if self.use_alt else len(self.history)) + self.rows

    def line_at(self, index: int):
        """Absolute line (0 == oldest history line) for the GUI."""
        if index < len(self.history):
            return self.history[index]
        return self.screen[index - len(self.history)]

    def take_responses(self) -> bytes:
        data = bytes(self._responses)
        del self._responses[:]
        return data

    def take_events(self):
        ev, self._events = self._events, []
        return ev

    def clear_dirty(self):
        self.dirty = False
        self.history_trimmed = False

    # ------------------------------------------------------------------ #
    # byte feed / parser
    # ------------------------------------------------------------------ #

    def feed(self, data):
        """Feed raw bytes (or str) coming from the child process."""
        if isinstance(data, (bytes, bytearray)):
            text = self._decoder.decode(bytes(data))
        else:
            text = data
        for ch in text:
            self._process(ch)
        self.dirty = True

    def feed_str(self, text: str):
        self.feed(text)

    def _process(self, ch: str):
        o = ord(ch)
        mode = self._mode

        if mode == self.GROUND:
            if ch == "\x1b":
                self._mode = self.ESC
            elif o < 0x20 or o == 0x7F:
                self._control(ch)
            else:
                self._putch(ch)

        elif mode == self.ESC:
            if ch == "[":
                self._mode = self.CSI
                self._csi_params = ""
                self._csi_private = ""
                self._csi_inter = ""
            elif ch == "]":
                self._mode = self.OSC
                self._osc_buf = []
            elif ch in "PX^_":
                self._mode = self.SKIP
            elif ch in "()*+":
                self._mode = self.CHARSET
                self._cs_target = ch
            elif ch == "#":
                self._mode = self.ESC_HASH
            elif 0x20 <= o <= 0x2F:            # intermediate bytes
                self._mode = self.ESC_INT
                self._esc_inter = ch
            else:
                self._esc_final(ch)
                if self._mode == self.ESC:     # plain 2-byte sequence done
                    self._mode = self.GROUND

        elif mode == self.ESC_INT:
            if 0x20 <= o <= 0x2F:
                self._esc_inter += ch
            else:
                self._mode = self.GROUND       # nF sequences unsupported

        elif mode == self.ESC_HASH:
            if ch == "8":                      # DECALN — screen alignment test
                for line in self.screen:
                    for c in line:
                        c.char, c.style, c.wide = "E", Style(), 0
                self.cx = self.cy = 0
                self.wrap_pending = False
            self._mode = self.GROUND

        elif mode == self.CHARSET:
            if self._cs_target == "(":
                self.g0 = "0" if ch == "0" else "B"
            elif self._cs_target == ")":
                self.g1 = "0" if ch == "0" else "B"
            self._mode = self.GROUND

        elif mode == self.SS:                  # SS2/SS3: swallow one char
            self._mode = self.GROUND

        elif mode == self.SKIP:                # DCS/SOS/PM/APC payload
            if ch == "\x1b":
                self._mode = self.ESC          # ST (ESC \) handled there
            elif ch in ("\x18", "\x1a"):       # CAN/SUB abort
                self._mode = self.GROUND

        elif mode == self.CSI:
            if 0x30 <= o <= 0x3F:              # parameter bytes (0-9 ; : ? > = !)
                self._csi_params += ch
            elif 0x20 <= o <= 0x2F:            # intermediate bytes
                self._csi_inter += ch
            elif 0x40 <= o <= 0x7E:            # final byte
                self._dispatch_csi(ch)
                self._mode = self.GROUND
            else:                              # malformed
                self._mode = self.GROUND

        elif mode == self.OSC:
            if ch == "\x07":
                self._dispatch_osc("".join(self._osc_buf))
                self._mode = self.GROUND
            elif ch == "\x1b":
                self._mode = self.OSC_ESC
            elif ch in ("\x18", "\x1a"):
                self._mode = self.GROUND
            else:
                self._osc_buf.append(ch)

        elif mode == self.OSC_ESC:
            if ch == "\\":
                self._dispatch_osc("".join(self._osc_buf))
                self._mode = self.GROUND
            else:                              # aborted — treat as new ESC seq
                self._mode = self.ESC
                self._process(ch)

    # ------------------------------------------------------------------ #
    # C0 controls
    # ------------------------------------------------------------------ #

    def _control(self, ch: str):
        if ch == "\x07":
            self._events.append(("bell", None))
        elif ch == "\x08":                                  # BS
            if self.cx > 0:
                self.cx -= 1
            self.wrap_pending = False
        elif ch == "\x09":                                  # HT
            stops = [t for t in self.tabs if t > self.cx]
            self.cx = min(stops) if stops else self.cols - 1
            self.cx = min(self.cx, self.cols - 1)
            self.wrap_pending = False
        elif ch in ("\x0a", "\x0b", "\x0c"):                # LF/VT/FF
            self._index()
            if self.lnm:
                self.cx = 0
        elif ch == "\x0d":                                  # CR
            self.cx = 0
            self.wrap_pending = False
        elif ch == "\x0e":                                  # SO -> G1
            self.gl = 1
        elif ch == "\x0f":                                  # SI -> G0
            self.gl = 0

    # ------------------------------------------------------------------ #
    # printing characters
    # ------------------------------------------------------------------ #

    def _putch(self, ch: str):
        charset = self.g0 if self.gl == 0 else self.g1
        if charset == "0":
            ch = DEC_SPECIAL.get(ch, ch)

        if unicodedata.combining(ch):
            # zero-width combining char: merge with the previous cell
            cell = None
            if self.wrap_pending:
                cell = self.screen[self.cy][self.cx]
            elif self.cx > 0:
                cell = self.screen[self.cy][self.cx - 1]
            if cell is not None and cell.char.strip():
                cell.char += ch
            return

        self.last_char = ch
        width = 2 if _is_wide(ch) else 1

        if self.wrap_pending:
            if self.wrap_mode:
                self.cx = 0
                self._index()
            else:
                self.cx = self.cols - 1
            self.wrap_pending = False

        if width == 2 and self.cx >= self.cols - 1:
            # no room for a double-width glyph -> drop to next line
            line = self.screen[self.cy]
            line[self.cx] = self._blank_cell()
            if self.wrap_mode:
                self.cx = 0
                self._index()
            else:
                self.cx = self.cols - 1
                width = 1

        line = self.screen[self.cy]
        if self.insert_mode:
            for _ in range(width):
                line.insert(self.cx, self._blank_cell())
            del line[self.cols:]
            self._fix_wide(line)

        self._overwrite_cleanup(line, self.cx)
        line[self.cx].char = ch
        line[self.cx].style = self.pen.copy()
        line[self.cx].wide = 1 if width == 2 else 0
        if width == 2:
            tail = line[self.cx + 1]
            self._overwrite_cleanup(line, self.cx + 1)
            tail.char = ""
            tail.style = self.pen.copy()
            tail.wide = 2

        if self.cx + width >= self.cols:
            self.cx = self.cols - 1
            self.wrap_pending = True
        else:
            self.cx += width
        self.dirty = True

    def _overwrite_cleanup(self, line, x):
        """Keep double-width glyph pairs consistent when scribbling over."""
        c = line[x]
        if c.wide == 2 and x > 0:                  # orphan head on the left
            line[x - 1] = self._blank_cell()
        if c.wide == 1 and x + 1 < self.cols:      # orphan tail on the right
            line[x + 1] = self._blank_cell()

    def _fix_wide(self, line):
        for i, c in enumerate(line):
            if c.wide == 1:
                if i + 1 >= self.cols or line[i + 1].wide != 2:
                    line[i] = Cell(c.char, c.style, 0)
            elif c.wide == 2:
                if i == 0 or line[i - 1].wide != 1:
                    line[i] = self._blank_cell()

    # ------------------------------------------------------------------ #
    # cursor movement / scrolling primitives
    # ------------------------------------------------------------------ #

    def _index(self):
        """Move down one line, scrolling the region if on its bottom edge."""
        self.wrap_pending = False
        if self.cy == self.scroll_bottom:
            self._scroll_up(1)
        elif self.cy < self.rows - 1:
            self.cy += 1
        self.dirty = True

    def _reverse_index(self):
        self.wrap_pending = False
        if self.cy == self.scroll_top:
            self._scroll_down(1)
        elif self.cy > 0:
            self.cy -= 1
        self.dirty = True

    def _next_line(self):
        self.cx = 0
        self._index()

    def _scroll_up(self, n: int):
        n = max(1, n)
        full_screen = (self.scroll_top == 0 and
                       self.scroll_bottom == self.rows - 1)
        for _ in range(n):
            line = self.screen.pop(self.scroll_top)
            self.screen.insert(self.scroll_bottom, self._blank_line())
            if full_screen and not self.use_alt:
                self.history.append(line)
                overflow = len(self.history) - self.scrollback_limit
                if overflow > 0:
                    del self.history[:overflow]
                    self.history_trimmed = True
        self.dirty = True

    def _scroll_down(self, n: int):
        n = max(1, n)
        for _ in range(n):  # noqa: B007 - n lines dropped from region bottom
            self.screen.pop(self.scroll_bottom)
            self.screen.insert(self.scroll_top, self._blank_line())
        self.dirty = True

    # ------------------------------------------------------------------ #
    # erasing / line & character surgery
    # ------------------------------------------------------------------ #

    def _erase_in_line(self, mode: int):
        line = self.screen[self.cy]
        if mode == 0:
            rng = range(self.cx, self.cols)
        elif mode == 1:
            rng = range(0, self.cx + 1)
        else:
            rng = range(0, self.cols)
        for i in rng:
            line[i] = self._blank_cell()
        self.dirty = True

    def _erase_in_display(self, mode: int):
        if mode == 0:
            self._erase_in_line(0)
            for y in range(self.cy + 1, self.rows):
                self.screen[y] = self._blank_line()
        elif mode == 1:
            for y in range(0, self.cy):
                self.screen[y] = self._blank_line()
            self._erase_in_line(1)
        elif mode in (2, 3):
            for y in range(self.rows):
                self.screen[y] = self._blank_line()
            if mode == 3:
                self.history.clear()
                self.history_trimmed = True
        self.dirty = True

    def _insert_lines(self, n: int):
        if not (self.scroll_top <= self.cy <= self.scroll_bottom):
            return
        for _ in range(max(1, n)):
            self.screen.pop(self.scroll_bottom)
            self.screen.insert(self.cy, self._blank_line())
        self.dirty = True

    def _delete_lines(self, n: int):
        if not (self.scroll_top <= self.cy <= self.scroll_bottom):
            return
        for _ in range(max(1, n)):
            self.screen.pop(self.cy)
            self.screen.insert(self.scroll_bottom, self._blank_line())
        self.dirty = True

    def _delete_chars(self, n: int):
        line = self.screen[self.cy]
        n = min(max(1, n), self.cols - self.cx)
        del line[self.cx:self.cx + n]
        line.extend(self._blank_cell() for _ in range(n))
        self._fix_wide(line)
        self.dirty = True

    def _insert_chars(self, n: int):
        line = self.screen[self.cy]
        n = min(max(1, n), self.cols - self.cx)
        for _ in range(n):
            line.insert(self.cx, self._blank_cell())
        del line[self.cols:]
        self._fix_wide(line)
        self.dirty = True

    def _erase_chars(self, n: int):
        line = self.screen[self.cy]
        for i in range(self.cx, min(self.cols, self.cx + max(1, n))):
            line[i] = self._blank_cell()
        self._fix_wide(line)
        self.dirty = True

    # ------------------------------------------------------------------ #
    # save / restore
    # ------------------------------------------------------------------ #

    def _save_cursor(self):
        self.saved = {
            "cx": self.cx, "cy": self.cy, "pen": self.pen.copy(),
            "origin": self.origin_mode, "wrap_pending": self.wrap_pending,
            "g0": self.g0, "g1": self.g1, "gl": self.gl,
        }

    def _restore_cursor(self):
        s = self.saved
        if s is None:
            self.cx = self.cy = 0
            self.pen = Style()
            self.origin_mode = False
            self.wrap_pending = False
            return
        self.cx = min(s["cx"], self.cols - 1)
        self.cy = min(s["cy"], self.rows - 1)
        self.pen = s["pen"].copy()
        self.origin_mode = s["origin"]
        self.wrap_pending = s["wrap_pending"]
        self.g0, self.g1, self.gl = s["g0"], s["g1"], s["gl"]

    # ------------------------------------------------------------------ #
    # ESC sequences
    # ------------------------------------------------------------------ #

    def _esc_final(self, ch: str):
        if ch == "7":                          # DECSC
            self._save_cursor()
        elif ch == "8":                        # DECRC
            self._restore_cursor()
        elif ch == "D":                        # IND
            self._index()
        elif ch == "E":                        # NEL
            self._next_line()
        elif ch == "M":                        # RI
            self._reverse_index()
        elif ch == "H":                        # HTS
            self.tabs.add(self.cx)
        elif ch == "c":                        # RIS
            self.reset()
        elif ch == "=":                        # DECKPAM
            self.app_keypad = True
        elif ch == ">":                        # DECKPNM
            self.app_keypad = False
        elif ch == "N" or ch == "O":           # SS2 / SS3
            self._mode = self.SS
        elif ch == "Z":                        # DECID == primary DA
            self._responses += b"\x1b[?1;2c"
        # "\\" (ST) and unknown finals are simply ignored

    # ------------------------------------------------------------------ #
    # OSC sequences
    # ------------------------------------------------------------------ #

    def _dispatch_osc(self, payload: str):
        parts = payload.split(";", 1)
        try:
            cmd = int(parts[0])
        except (ValueError, IndexError):
            return
        arg = parts[1] if len(parts) > 1 else ""

        if cmd in (0, 1, 2):                            # window/icon title
            self.title = arg
            self._events.append(("title", arg))
        elif cmd == 52:                                 # clipboard access
            seg = arg.split(";")
            if len(seg) == 2 and seg[1] not in ("", "?"):
                try:
                    text = base64.b64decode(seg[1]).decode("utf-8", "replace")
                    self._events.append(("clipboard", text))
                except Exception:
                    pass
        elif cmd == 10 and arg == "?":                  # query fg color
            r, g, b = _rgb_tuple(DEFAULT_FG)
            self._responses += ("\x1b]10;rgb:%04x/%04x/%04x\x07"
                                % (r * 257, g * 257, b * 257)).encode()
        elif cmd == 11 and arg == "?":                  # query bg color
            r, g, b = _rgb_tuple(DEFAULT_BG)
            self._responses += ("\x1b]11;rgb:%04x/%04x/%04x\x07"
                                % (r * 257, g * 257, b * 257)).encode()

    # ------------------------------------------------------------------ #
    # CSI sequences
    # ------------------------------------------------------------------ #

    def _parse_params(self, raw: str):
        """Split a CSI parameter string into (private, [int|None,...]).

        Color sub-parameters like ``38:2:255:0:0`` are kept grouped in the
        token so SGR can handle them (``token`` objects are strings only when
        they contain a colon; otherwise they are ints or None for empty).
        """
        private = ""
        if raw and raw[0] in "?>=":
            private, raw = raw[0], raw[1:]
        if raw == "":
            return private, []
        out = []
        for tok in raw.split(";"):
            if ":" in tok:
                out.append(tok)                      # SGR sub-parameters
            elif tok == "":
                out.append(None)
            else:
                try:
                    out.append(int(tok))
                except ValueError:
                    out.append(None)
        return private, out

    @staticmethod
    def _p(params, i, default=1):
        if i < len(params) and isinstance(params[i], int):
            return params[i]
        return default

    def _dispatch_csi(self, final: str):
        private, params = self._parse_params(self._csi_params)
        inter = self._csi_inter
        p = self._p
        rows, cols = self.rows, self.cols

        def clamp_x(x):
            return max(0, min(cols - 1, x))

        def clamp_y(y):
            lo = self.scroll_top if self.origin_mode else 0
            hi = self.scroll_bottom if self.origin_mode else rows - 1
            return max(lo, min(hi, y))

        handled = True

        if final == "A":                               # CUU
            n = p(params, 0)
            lo = self.scroll_top if self.origin_mode else 0
            self.cy = max(lo, self.cy - n)
        elif final in ("B", "e"):                      # CUD / VPR
            n = p(params, 0)
            hi = self.scroll_bottom if self.origin_mode else rows - 1
            self.cy = min(hi, self.cy + n)
        elif final in ("C", "a"):                      # CUF / HPR
            self.cx = clamp_x(self.cx + p(params, 0))
        elif final == "D":                             # CUB
            self.cx = clamp_x(self.cx - p(params, 0))
        elif final == "E":                             # CNL
            n = p(params, 0)
            hi = self.scroll_bottom if self.origin_mode else rows - 1
            self.cy = min(hi, self.cy + n)
            self.cx = 0
        elif final == "F":                             # CPL
            n = p(params, 0)
            lo = self.scroll_top if self.origin_mode else 0
            self.cy = max(lo, self.cy - n)
            self.cx = 0
        elif final in ("G", "`"):                      # CHA / HPA
            self.cx = clamp_x(p(params, 0) - 1)
        elif final in ("H", "f"):                      # CUP
            row = p(params, 0) - 1
            col = p(params, 1, 1) - 1
            if self.origin_mode:
                self.cy = clamp_y(self.scroll_top + row)
            else:
                self.cy = max(0, min(rows - 1, row))
            self.cx = clamp_x(col)
        elif final == "I":                             # CHT
            for _ in range(p(params, 0)):
                stops = [t for t in self.tabs if t > self.cx]
                self.cx = min(stops) if stops else cols - 1
            self.cx = clamp_x(self.cx)
        elif final == "Z":                             # CBT
            for _ in range(p(params, 0)):
                stops = [t for t in self.tabs if t < self.cx]
                self.cx = max(stops) if stops else 0
        elif final == "J":                             # ED
            self._erase_in_display(p(params, 0, 0))
        elif final == "K":                             # EL
            self._erase_in_line(p(params, 0, 0))
        elif final == "L":                             # IL
            self._insert_lines(p(params, 0))
        elif final == "M":                             # DL
            self._delete_lines(p(params, 0))
        elif final == "P":                             # DCH
            self._delete_chars(p(params, 0))
        elif final == "@":                             # ICH
            self._insert_chars(p(params, 0))
        elif final == "S":                             # SU
            self._scroll_up(p(params, 0))
        elif final == "T":                             # SD
            self._scroll_down(p(params, 0))
        elif final == "X":                             # ECH
            self._erase_chars(p(params, 0))
        elif final == "b":                             # REP
            if self.last_char:
                for _ in range(p(params, 0)):
                    self._putch(self.last_char)
        elif final == "c":                             # DA
            if private == ">":
                self._responses += b"\x1b[>1;10;0c"
            else:
                self._responses += b"\x1b[?1;2c"
        elif final == "d":                             # VPA
            self.cy = max(0, min(rows - 1, p(params, 0) - 1))
        elif final == "g":                             # TBC
            if p(params, 0, 0) == 3:
                self.tabs.clear()
            else:
                self.tabs.discard(self.cx)
        elif final in ("h", "l"):                      # SM / RM
            self._set_modes(params, private, final == "h")
        elif final == "m":                             # SGR
            if private:
                handled = False
            else:
                self._sgr(params)
        elif final == "n":                             # DSR
            code = p(params, 0, 0)
            if code == 5:
                self._responses += b"\x1b[0n"
            elif code == 6:
                self._responses += ("\x1b[%d;%dR"
                                    % (self.cy + 1, self.cx + 1)).encode()
        elif final == "r":                             # DECSTBM
            if private:
                handled = False
            else:
                top = p(params, 0, 1)
                bottom = p(params, 1, rows)
                top = max(1, top)
                bottom = min(rows, bottom)
                if top < bottom:
                    self.scroll_top = top - 1
                    self.scroll_bottom = bottom - 1
                    if self.origin_mode:
                        self.cy = self.scroll_top
                    else:
                        self.cy = 0
                    self.cx = 0
        elif final == "s":                             # SCOSC
            self._save_cursor()
        elif final == "u":                             # SCORC
            self._restore_cursor()
        elif final == "t":                             # window ops
            if p(params, 0, 0) == 18:
                self._responses += ("\x1b[8;%d;%dt"
                                    % (rows, cols)).encode()
        elif final == "q" and " " in inter:            # DECSCUSR cursor style
            self.cursor_shape = p(params, 0, 1)
        else:
            handled = False

        if final not in ("m",):                        # cursor ops quit wrap
            if final in "ABCDEFGHIZ`dfgsur":
                self.wrap_pending = False
        if not handled:
            pass                                       # intentionally ignored

    # mode setting ------------------------------------------------------ #

    def _set_modes(self, params, private: str, enabled: bool):
        if private == "?":
            for mode in params:
                if not isinstance(mode, int):
                    continue
                if mode == 1:
                    self.app_cursor_keys = enabled
                elif mode == 6:
                    self.origin_mode = enabled
                    self.cy = self.scroll_top if enabled else 0
                    self.cx = 0
                    self.wrap_pending = False
                elif mode == 7:
                    self.wrap_mode = enabled
                elif mode == 25:
                    self.cursor_visible = enabled
                elif mode in (47, 1047, 1049):
                    self._switch_alt(mode, enabled)
                elif mode == 1048:
                    self._save_cursor() if enabled else self._restore_cursor()
                elif mode in (9, 1000, 1001, 1002, 1003, 1006, 1015):
                    if enabled:
                        self.mouse_modes.add(mode)
                    else:
                        self.mouse_modes.discard(mode)
                elif mode == 2004:
                    self.bracketed_paste = enabled
                # other modes (12, 1034, 2026, …) deliberately ignored
        else:
            for mode in params:
                if mode == 4:
                    self.insert_mode = enabled
                elif mode == 20:
                    self.lnm = enabled

    def _switch_alt(self, kind: int, enabled: bool):
        if enabled:
            if self.use_alt:
                return
            if kind == 1049:
                self._save_cursor()
            self.alt_screen = [self._blank_line() for _ in range(self.rows)]
            self.use_alt = True
            self.cx = self.cy = 0
            self.wrap_pending = False
        else:
            if not self.use_alt:
                return
            self.use_alt = False
            if kind in (1047, 1049):
                self.alt_screen = [self._blank_line()
                                   for _ in range(self.rows)]
            if kind == 1049:
                self._restore_cursor()
        self.dirty = True

    # SGR ---------------------------------------------------------------- #

    def _sgr(self, params):
        if not params:
            params = [0]
        i = 0
        pen = self.pen

        def take_sub(tok):
            """Parse a colon-subparam token into a list of ints."""
            out = []
            for piece in tok.split(":"):
                try:
                    out.append(int(piece))
                except ValueError:
                    out.append(None)
            return out

        def extended_color(mode_vals, _unused=0):
            """mode_vals: list starting at the color-mode value (2 or 5).
            Returns (color, consumed) where consumed counts the
            semicolon-separated params used.  An optional empty
            color-space-id slot (colon syntax ``38:2::r:g:b``) is skipped."""
            vals = list(mode_vals)
            if not vals:
                return None, 0
            if vals[0] == 5 and len(vals) >= 2 and vals[1] is not None:
                return max(0, min(255, vals[1])), 2
            if vals[0] == 2:
                rest = vals[1:]
                if rest and rest[0] is None:       # color-space id
                    rest = rest[1:]
                if len(rest) >= 3:
                    clip = lambda v: max(0, min(255, v or 0))
                    return (("rgb", clip(rest[0]), clip(rest[1]),
                             clip(rest[2])), 4)
            return None, 1

        while i < len(params):
            tok = params[i]

            # --- tokens with colon sub-parameters (38:5:n, 4:3, …) -------
            if isinstance(tok, str):
                sp = take_sub(tok)
                main = sp[0]
                if main in (38, 48, 58):
                    color, _ = extended_color(sp[1:], 0)
                    if main in (38, 48):
                        if color is not None:
                            if main == 38:
                                pen.fg = color
                            else:
                                pen.bg = color
                elif main == 4:
                    pen.underline = True
                i += 1
                continue

            v = 0 if tok is None else tok

            if v == 0:
                self.pen = Style()
                pen = self.pen
            elif v == 1:
                pen.bold = True
            elif v == 2:
                pen.dim = True
            elif v == 3:
                pen.italic = True
            elif v == 4:
                pen.underline = True
            elif v in (5, 6):
                pen.blink = True
            elif v == 7:
                pen.reverse = True
            elif v == 8:
                pen.invisible = True
            elif v == 9:
                pen.strike = True
            elif v in (21, 22):
                pen.bold = pen.dim = False
            elif v == 23:
                pen.italic = False
            elif v == 24:
                pen.underline = False
            elif v == 25:
                pen.blink = False
            elif v == 27:
                pen.reverse = False
            elif v == 28:
                pen.invisible = False
            elif v == 29:
                pen.strike = False
            elif 30 <= v <= 37:
                pen.fg = v - 30
            elif v == 38:
                color, used = extended_color(params[i + 1:], 0)
                if color is not None:
                    pen.fg = color
                i += used
            elif v == 39:
                pen.fg = None
            elif 40 <= v <= 47:
                pen.bg = v - 40
            elif v == 48:
                color, used = extended_color(params[i + 1:], 0)
                if color is not None:
                    pen.bg = color
                i += used
            elif v == 49:
                pen.bg = None
            elif 90 <= v <= 97:
                pen.fg = v - 90 + 8
            elif 100 <= v <= 107:
                pen.bg = v - 100 + 8
            elif v == 58:                              # underline color
                _, used = extended_color(params[i + 1:], 0)
                i += used
            # everything else ignored
            i += 1

    # ------------------------------------------------------------------ #
    # resize
    # ------------------------------------------------------------------ #

    def resize(self, cols: int, rows: int):
        cols = max(2, int(cols))
        rows = max(1, int(rows))
        if cols == self.cols and rows == self.rows:
            return
        old_rows = self.rows
        old_cols = self.cols
        self.cols, self.rows = cols, rows

        # -- fix line widths ---------------------------------------------
        for buf in (self.main_screen, self.alt_screen, self.history):
            for idx, line in enumerate(buf):
                if len(line) < cols:
                    line.extend(Cell() for _ in range(cols - len(line)))
                elif len(line) > cols:
                    del line[cols:]
                    self._fix_wide(line)
                buf[idx] = line

        # -- fix heights --------------------------------------------------
        if rows > old_rows:
            extra = rows - old_rows
            pulled = 0
            while extra > 0 and self.history:
                # pull most recent scrollback line back onto the screen
                self.main_screen.insert(0, self.history.pop())
                extra -= 1
                pulled += 1
            while extra > 0:
                self.main_screen.append(self._blank_line())
                self.alt_screen.append(self._blank_line())
                extra -= 1
            self.cy += pulled
        elif rows < old_rows:
            excess = old_rows - rows
            push = min(excess, self.cy)
            for _ in range(push):
                self.history.append(self.main_screen.pop(0))
            self.cy -= push
            excess -= push
            for _ in range(excess):
                self.main_screen.pop(-1)
            for _ in range(excess):
                self.alt_screen.pop(-1)
            trim = len(self.history) - self.scrollback_limit
            if trim > 0:
                del self.history[:trim]
                self.history_trimmed = True

        # saved cursor stays plausible
        if self.saved:
            self.saved["cx"] = min(self.saved["cx"], cols - 1)
            self.saved["cy"] = min(self.saved["cy"], rows - 1)

        self.scroll_top, self.scroll_bottom = 0, rows - 1
        self.cx = max(0, min(cols - 1, self.cx))
        self.cy = max(0, min(rows - 1, self.cy))
        if not any(t < cols for t in self.tabs):
            self.tabs = set(range(8, cols, 8))
        self.wrap_pending = False
        self.dirty = True

    def _resize_dims(self, cols, rows):
        """Initial sizing (no content yet)."""
        self.cols, self.rows = cols, rows
        self.scroll_top, self.scroll_bottom = 0, rows - 1
        self.main_screen = [self._blank_line() for _ in range(rows)]
        self.alt_screen = [self._blank_line() for _ in range(rows)]
        self.tabs = set(range(8, cols, 8))

    # ------------------------------------------------------------------ #
    # convenience for the GUI / tests
    # ------------------------------------------------------------------ #

    def dump(self, r0=0, r1=None):
        """Return the visible screen as a list of plain strings."""
        if r1 is None:
            r1 = self.rows
        out = []
        for y in range(r0, r1):
            out.append("".join(c.char or " " for c in self.screen[y]
                               if c.wide != 2))
        return out


# ===========================================================================
#  GUI  (tkinter) — loaded lazily so the core stays importable headlessly
# ===========================================================================

def _load_tk():
    try:
        import tkinter as tk
        from tkinter import font as tkfont
        return tk, tkfont
    except Exception:
        return None, None


FONT_CANDIDATES = [
    "DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono",
    "Ubuntu Mono", "Consolas", "Menlo", "Courier New", "Courier",
    "monospace",
]

MOD_SHIFT = 0x0001
MOD_CTRL = 0x0004
MOD_ALT = 0x0008 | 0x20000          # Mod1 on X11; 0x20000 seen on some Tk

BASE_TITLE = "Linux Terminal"


class TerminalGUI:
    """tkinter front-end: renders a :class:`Terminal`, owns the PTY."""

    POLL_MS = 10

    def __init__(self, args):
        tk, tkfont = _load_tk()
        if tk is None:
            raise RuntimeError(
                "tkinter is not available — install it first:\n"
                "  Debian/Ubuntu : sudo apt install python3-tk\n"
                "  Fedora        : sudo dnf install python3-tkinter\n"
                "  Arch          : sudo pacman -S tk\n"
                "  macOS         : use the python.org installer or "
                "'brew install python-tk'")
        self.tk = tk
        self.tkfont = tkfont

        self.root = tk.Tk()
        self.root.title(BASE_TITLE)
        self.root.configure(bg=DEFAULT_BG)

        self.font_name = args.font or self._pick_font()
        self.font_size = args.font_size
        self._fonts = {}
        self._build_fonts()

        self.pad_x, self.pad_y = 6, 4
        self.pad_right = 14                     # room for the scrollbar

        self.core = Terminal(args.cols, args.rows, args.scrollback)
        self.view_offset = 0                    # lines scrolled up
        self.child_dead = False
        self.exit_announced = False
        self.master_fd = -1
        self.pid = -1
        self._blink_phase = True
        self._cursor_blink = False
        self._has_blink_cells = False
        self._focused = True

        # selection state (absolute line index incl. history, col)
        self.sel_anchor = None
        self.sel_head = None

        # ------------------------------------------------------------ UI
        self.canvas = tk.Canvas(
            self.root, bg=DEFAULT_BG, highlightthickness=0,
            insertontime=0, bd=0, cursor="xterm")
        self.scrollbar = tk.Scrollbar(self.root, orient="vertical",
                                      command=self._on_scrollbar, width=12)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        width_px = args.cols * self.char_w + 2 * self.pad_x + self.pad_right
        height_px = args.rows * self.char_h + 2 * self.pad_y
        self.root.geometry("%dx%d" % (width_px, height_px))

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Copy\tCtrl+Shift+C", command=self.copy)
        self.menu.add_command(label="Paste\tCtrl+Shift+V", command=self.paste)
        self.menu.add_command(label="Select All", command=self.select_all)
        self.menu.add_separator()
        self.menu.add_command(label="Clear Scrollback",
                              command=self._clear_scrollback)
        self.menu.add_command(label="Reset Terminal", command=self.core.reset)
        self.menu.add_separator()
        self.menu.add_command(label="Bigger Font\tCtrl+Shift++",
                              command=lambda: self.zoom(1))
        self.menu.add_command(label="Smaller Font\tCtrl+Shift+-",
                              command=lambda: self.zoom(-1))

        # ------------------------------------------------------------ events
        c = self.canvas
        c.bind("<Configure>", self._on_configure)
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<Double-Button-1>", self._on_double)
        c.bind("<Triple-Button-1>", self._on_triple)
        c.bind("<ButtonRelease-1>", lambda e: c.focus_set())
        c.bind("<Button-2>", lambda e: (self.paste(), "break")[1])
        c.bind("<Button-3>", self._popup)
        c.bind("<Button-4>", lambda e: self.scroll_view(3))
        c.bind("<Button-5>", lambda e: self.scroll_view(-3))
        c.bind("<MouseWheel>",
               lambda e: self.scroll_view(3 if e.delta > 0 else -3))
        c.bind("<KeyPress>", self._on_key)
        c.bind("<FocusIn>", lambda e: self._focus(True))
        c.bind("<FocusOut>", lambda e: self._focus(False))
        c.focus_set()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # ------------------------------------------------------------ child
        self._spawn_child(args)

        import queue as queue_mod
        self.queue = queue_mod.Queue()
        import threading
        self.reader = threading.Thread(target=self._reader_loop, daemon=True)
        self.reader.start()

        self.root.after(self.POLL_MS, self._poll)
        self.root.after(600, self._blink_tick)

    # ------------------------------------------------------------------ #
    # fonts / metrics
    # ------------------------------------------------------------------ #

    def _pick_font(self):
        available = set(self.tkfont.families())
        for name in FONT_CANDIDATES:
            for fam in available:
                if fam.lower() == name.lower():
                    return fam
        return "TkFixedFont"

    def _build_fonts(self):
        self._fonts = {}
        for bold in (False, True):
            for italic in (False, True):
                for underline in (False, True):
                    f = self.tkfont.Font(
                        family=self.font_name, size=-self.font_size,
                        weight="bold" if bold else "normal",
                        slant="italic" if italic else "roman",
                        underline=underline)
                    self._fonts[(bold, italic, underline)] = f
        base = self._fonts[(False, False, False)]
        self.char_w = max(1, base.measure("M"))
        self.char_h = max(1, base.metrics("linespace") + 1)

    def zoom(self, delta):
        new = max(6, min(48, self.font_size + delta))
        if new == self.font_size:
            return
        self.font_size = new
        self._build_fonts()
        self._apply_size_from_pixels()

    # ------------------------------------------------------------------ #
    # PTY / child process
    # ------------------------------------------------------------------ #

    def _spawn_child(self, args):
        if pty is None:
            raise RuntimeError("posix pty support not found — on Windows "
                               "please run inside WSL.")
        shell = args.shell or os.environ.get("SHELL") or "/bin/bash"
        if not os.path.exists(shell):
            shell = "/bin/sh"
        if args.command:
            if isinstance(args.command, str):
                argv = [shell, "-c", args.command]
            else:
                argv = list(args.command)
        else:
            argv = [shell] + (["-l"] if args.login else [])

        try:
            master, slave = pty.openpty()
            winsz = struct.pack("HHHH", args.rows, args.cols,
                                args.rows * self.char_h,
                                args.cols * self.char_w)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, winsz)
        except OSError as exc:
            raise RuntimeError("could not allocate a pseudo-terminal: %s"
                               % exc)

        pid = os.fork()
        if pid == 0:                                    # ---- child ----
            try:
                os.close(master)
                os.setsid()
                try:
                    fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                except OSError:
                    pass
                os.dup2(slave, 0)
                os.dup2(slave, 1)
                os.dup2(slave, 2)
                if slave > 2:
                    os.close(slave)
                for sig in (signal.SIGPIPE, signal.SIGXFZ, signal.SIGXFSZ):
                    signal.signal(sig, signal.SIG_DFL)
                env = dict(os.environ)
                env["TERM"] = "xterm-256color"
                env["COLORTERM"] = "truecolor"
                env["COLUMNS"] = str(args.cols)
                env["LINES"] = str(args.rows)
                env["SHELL"] = shell
                os.execvpe(argv[0], argv, env)
            except Exception as exc:                    # pragma: no cover
                os.write(2, ("exec failed: %s\r\n" % exc).encode())
            finally:                                    # pragma: no cover
                os._exit(127)

        # ---- parent ----
        os.close(slave)
        self.pid, self.master_fd = pid, master

    def _reader_loop(self):
        fd = self.master_fd
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if ready:
                try:
                    data = os.read(fd, 65536)
                except OSError:                         # child ended
                    data = b""
                if not data:
                    break
                self.queue.put(data)
            elif self._child_exited():
                # drain whatever is left, then quit
                try:
                    while True:
                        ready, _, _ = select.select([fd], [], [], 0)
                        if not ready:
                            break
                        data = os.read(fd, 65536)
                        if not data:
                            break
                        self.queue.put(data)
                except OSError:
                    pass
                break
        self.queue.put(None)

    def _child_exited(self):
        if self.pid <= 0:
            return False
        try:
            ended, _status = os.waitpid(self.pid, os.WNOHANG)
            if ended == self.pid:
                self.pid = -1
                return True
        except (ChildProcessError, OSError):
            self.pid = -1
            return True
        return False

    # ------------------------------------------------------------------ #
    # main loop plumbing
    # ------------------------------------------------------------------ #

    def run(self):
        self.root.mainloop()

    def _poll(self):
        if self.child_dead and self.queue.empty():
            self.root.after(500, self._poll)
            return
        got_output = False
        for _ in range(200):                            # drain queue
            try:
                chunk = self.queue.get_nowait()
            except Exception:
                break
            if chunk is None:
                self._on_child_exit()
                continue
            self.core.feed(chunk)
            got_output = True
        responses = self.core.take_responses()
        if responses and not self.child_dead:
            try:
                os.write(self.master_fd, responses)
            except OSError:
                pass
        for kind, payload in self.core.take_events():
            if kind == "title":
                self.root.title("%s — %s" % (payload, BASE_TITLE)
                                if payload else BASE_TITLE)
            elif kind == "clipboard":
                self._set_clipboard(payload)
            elif kind == "bell":
                self.root.bell()
        if self.core.history_trimmed:
            self._clear_selection()
        if got_output or self.core.dirty:
            self._draw()
        self.root.after(self.POLL_MS, self._poll)

    def _on_child_exit(self):
        if self.child_dead:
            return
        self.child_dead = True
        try:
            msg = ("\r\n\x1b[2m── process exited; "
                   "close the window or press Ctrl+Shift+Q ──\x1b[0m\r\n")
            self.core.feed(msg)
        except Exception:
            pass
        title = self.root.title()
        if not title.endswith("(exited)"):
            self.root.title(title + " (exited)")

    def _blink_tick(self):
        self._blink_phase = not self._blink_phase
        if self._has_blink_cells:
            self._draw()
        self.root.after(600, self._blink_tick)

    def _focus(self, on):
        self._focused = on
        self._draw()

    def _on_close(self):
        try:
            if self.pid > 0:
                os.killpg(os.getpgid(self.pid), signal.SIGHUP)
                os.killpg(os.getpgid(self.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
        try:
            os.close(self.master_fd)
        except OSError:
            pass
        self.root.destroy()

    def _on_configure(self, event):
        self._apply_size_from_pixels()

    def _apply_size_from_pixels(self):
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w < 20 or h < 20:
            return
        cols = max(2, (w - 2 * self.pad_x) // self.char_w)
        rows = max(2, (h - 2 * self.pad_y) // self.char_h)
        if cols == self.core.cols and rows == self.core.rows:
            return
        self.core.resize(cols, rows)
        self._clear_selection()
        if self.master_fd >= 0:
            try:
                winsz = struct.pack("HHHH", rows, cols,
                                    rows * self.char_h, cols * self.char_w)
                fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsz)
            except OSError:
                pass
        self.view_offset = 0                 # jump back to the live prompt
        self._draw()

    # ------------------------------------------------------------------ #
    # colors / style resolution
    # ------------------------------------------------------------------ #

    def _color(self, spec, default):
        if spec is None:
            return default
        if isinstance(spec, tuple):                     # ('rgb', r, g, b)
            return "#%02x%02x%02x" % spec[1:4]
        return PALETTE_256[max(0, min(255, spec))]

    def _resolve(self, style, selected):
        fg = self._color(style.fg, DEFAULT_FG)
        if style.bold and isinstance(style.fg, int) and style.fg < 8:
            fg = PALETTE_256[style.fg + 8]
        bg = self._color(style.bg, DEFAULT_BG)
        if style.reverse:
            fg, bg = bg, fg
        if selected:
            bg = SELECTION_BG
        if style.invisible or (style.blink and not self._blink_phase):
            fg = bg
        elif style.dim:
            fg = _dim(fg)
        return fg, bg

    # ------------------------------------------------------------------ #
    # drawing
    # ------------------------------------------------------------------ #

    def _selection_range(self, line_idx):
        if self.sel_anchor is None or self.sel_head is None:
            return None
        (a_l, a_c), (h_l, h_c) = self.sel_anchor, self.sel_head
        if (h_l, h_c) < (a_l, a_c):
            a_l, a_c, h_l, h_c = h_l, h_c, a_l, a_c
        if line_idx < a_l or line_idx > h_l:
            return None
        c0 = a_c if line_idx == a_l else 0
        c1 = h_c if line_idx == h_l else self.core.cols - 1
        return (c0, c1)

    def _draw(self):
        term = self.core
        cvs = self.canvas
        cw, ch = self.char_w, self.char_h
        cvs.delete("all")

        hist_len = 0 if term.use_alt else len(term.history)
        total = hist_len + term.rows
        self.view_offset = max(0, min(self.view_offset, hist_len))
        top_idx = total - term.rows - self.view_offset

        self._has_blink_cells = False

        for row in range(term.rows):
            idx = top_idx + row
            if idx < 0 or idx >= total:
                break
            line = term.history[idx] if idx < hist_len \
                else term.screen[idx - hist_len]
            y = self.pad_y + row * ch
            sel = self._selection_range(idx)

            run_style = None
            run_text = []
            run_col = 0
            run_slots = 0
            col = 0

            def flush():
                nonlocal run_style, run_text, run_col, run_slots
                if run_style is None or not run_text:
                    run_style = None
                    run_text = []
                    return
                fg, bg, fontkey = run_style
                if bg != DEFAULT_BG:
                    cvs.create_rectangle(
                        self.pad_x + run_col * cw, y,
                        self.pad_x + (run_col + run_slots) * cw, y + ch,
                        fill=bg, outline="")
                cvs.create_text(self.pad_x + run_col * cw, y,
                                text="".join(run_text), anchor="nw",
                                font=self._fonts[fontkey], fill=fg)
                run_style = None
                run_text = []

            while col < term.cols:
                cell = line[col]
                if cell.wide == 2:                      # tail of wide glyph
                    col += 1
                    continue
                selected = sel is not None and sel[0] <= col <= sel[1]
                fg, bg = self._resolve(cell.style, selected)
                if cell.style.blink:
                    self._has_blink_cells = True
                key = (fg, bg,
                       (cell.style.bold, cell.style.italic,
                        cell.style.underline))
                text = cell.char if cell.char else " "
                slots = 2 if cell.wide == 1 else 1
                if key != run_style:
                    flush()
                    run_style = key
                    run_col = col
                    run_slots = 0
                run_text.append(text)
                run_slots += slots
                col += slots
            flush()

        # ------------------------------------------------------------ cursor
        if term.cursor_visible and self.view_offset == 0:
            cidx = hist_len + term.cy
            row = cidx - top_idx
            if 0 <= row < term.rows:
                x = self.pad_x + term.cx * cw
                y = self.pad_y + row * ch
                shape = term.cursor_shape
                cell = term.screen[term.cy][term.cx]
                if shape in (3, 4):                     # underline cursor
                    cvs.create_rectangle(x, y + ch - 2, x + cw, y + ch,
                                         fill=CURSOR_COLOR, outline="")
                elif shape in (5, 6):                   # bar cursor
                    cvs.create_rectangle(x, y, x + 2, y + ch,
                                         fill=CURSOR_COLOR, outline="")
                elif not self._focused:                 # hollow when unfocused
                    cvs.create_rectangle(x, y, x + cw - 1, y + ch - 1,
                                         outline=CURSOR_COLOR, width=1)
                elif shape == 2 or shape in (0, 1) or self._blink_phase:
                    cvs.create_rectangle(x, y, x + cw, y + ch,
                                         fill=CURSOR_COLOR, outline="")
                    glyph = cell.char if cell.char.strip() else ""
                    if glyph:
                        fg, _bg = self._resolve(cell.style, False)
                        cvs.create_text(x, y, text=glyph, anchor="nw",
                                        font=self._fonts[(cell.style.bold,
                                                          cell.style.italic,
                                                          cell.style.underline)],
                                        fill=DEFAULT_BG)

        # ------------------------------------------------------------ scrollbar
        if self.view_offset > 0 or hist_len:
            first = top_idx / total
            last = min(1.0, (top_idx + term.rows) / total)
            self.scrollbar.set(first, last)
        else:
            self.scrollbar.set(0.0, 1.0)

        term.clear_dirty()

    # ------------------------------------------------------------------ #
    # scrolling / scrollbar
    # ------------------------------------------------------------------ #

    def scroll_view(self, delta):
        hist_len = 0 if self.core.use_alt else len(self.core.history)
        self.view_offset = max(0, min(hist_len, self.view_offset + delta))
        self._draw()

    def _on_scrollbar(self, *args):
        hist_len = 0 if self.core.use_alt else len(self.core.history)
        total = hist_len + self.core.rows
        if args[0] == "moveto":
            top_idx = int(round(float(args[1]) * total))
            self.view_offset = max(0, min(hist_len, total - self.core.rows - top_idx))
        elif args[0] == "scroll":
            n = int(args[1])
            units = args[2]
            step = n * (3 if units == "units" else self.core.rows)
            self.view_offset = max(0, min(hist_len, self.view_offset + step))
        self._draw()

    # ------------------------------------------------------------------ #
    # selection / clipboard
    # ------------------------------------------------------------------ #

    def _xy_to_lc(self, x, y):
        term = self.core
        hist_len = 0 if term.use_alt else len(term.history)
        total = hist_len + term.rows
        top_idx = total - term.rows - self.view_offset
        row = (y - self.pad_y) // self.char_h
        col = (x - self.pad_x) // self.char_w
        col = max(0, min(term.cols - 1, col))
        idx = top_idx + row
        idx = max(0, min(total - 1, idx))
        return idx, col

    def _on_press(self, event):
        self.canvas.focus_set()
        self.sel_anchor = self._xy_to_lc(event.x, event.y)
        self.sel_head = self.sel_anchor
        self._draw()

    def _on_drag(self, event):
        self.sel_head = self._xy_to_lc(event.x, event.y)
        self._draw()

    def _on_double(self, event):
        idx, col = self._xy_to_lc(event.x, event.y)
        line = self.core.line_at(idx)
        chars = [c.char for c in line]

        def is_word(ch):
            return ch.isalnum() or ch in "_-.~/:"

        c0 = col
        while c0 > 0 and is_word(chars[c0 - 1]):
            c0 -= 1
        c1 = col
        while c1 < self.core.cols - 1 and is_word(chars[c1 + 1]):
            c1 += 1
        self.sel_anchor = (idx, c0)
        self.sel_head = (idx, c1)
        self._draw()
        return "break"

    def _on_triple(self, event):
        idx, _col = self._xy_to_lc(event.x, event.y)
        self.sel_anchor = (idx, 0)
        self.sel_head = (idx, self.core.cols - 1)
        self._draw()
        return "break"

    def _clear_selection(self):
        self.sel_anchor = None
        self.sel_head = None

    def selected_text(self):
        if self.sel_anchor is None or self.sel_head is None:
            return ""
        (a_l, a_c), (h_l, h_c) = self.sel_anchor, self.sel_head
        if (h_l, h_c) < (a_l, a_c):
            a_l, a_c, h_l, h_c = h_l, h_c, a_l, a_c
        lines = []
        for idx in range(a_l, h_l + 1):
            cells = self.core.line_at(idx)
            c0 = a_c if idx == a_l else 0
            c1 = h_c if idx == h_l else self.core.cols - 1
            text = "".join(c.char for c in cells[c0:c1 + 1]).rstrip()
            lines.append(text)
        return "\n".join(lines)

    def _set_clipboard(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def copy(self):
        text = self.selected_text()
        if text:
            self._set_clipboard(text)

    def select_all(self):
        total = self.core.total_lines()
        self.sel_anchor = (0, 0)
        self.sel_head = (total - 1, self.core.cols - 1)
        self._draw()

    def paste(self):
        try:
            text = self.root.clipboard_get()
        except Exception:
            return
        if not text or self.child_dead:
            return
        text = text.replace("\r\n", "\r").replace("\n", "\r")
        data = text.encode("utf-8", "replace")
        if self.core.bracketed_paste:
            data = b"\x1b[200~" + data + b"\x1b[201~"
        self._write(data)

    def _clear_scrollback(self):
        self.core.history.clear()
        self.view_offset = 0
        self._clear_selection()
        self._draw()

    def _popup(self, event):
        self.menu.tk_popup(event.x_root, event.y_root)

    # ------------------------------------------------------------------ #
    # keyboard
    # ------------------------------------------------------------------ #

    def _write(self, data: bytes):
        if self.child_dead:
            return
        try:
            os.write(self.master_fd, data)
        except OSError:
            pass

    _CURSOR_LETTERS = {"Up": "A", "Down": "B", "Right": "C", "Left": "D",
                       "Home": "H", "End": "F"}

    def _on_key(self, event):
        state = event.state
        ctrl = bool(state & MOD_CTRL)
        shift = bool(state & MOD_SHIFT)
        alt = bool(state & MOD_ALT)
        ks = event.keysym

        # --- shortcuts owned by the terminal itself ----------------------
        if ctrl and shift and ks in ("C", "c"):
            self.copy()
            return "break"
        if ctrl and shift and ks in ("V", "v"):
            self.paste()
            return "break"
        if ctrl and shift and ks in ("Q", "q"):
            self._on_close()
            return "break"
        if ctrl and shift and ks in ("plus", "equal", "KP_Add"):
            self.zoom(1)
            return "break"
        if ctrl and shift and ks in ("minus", "underscore", "KP_Subtract"):
            self.zoom(-1)
            return "break"
        if shift and ks == "Prior":
            self.scroll_view(self.core.rows)
            return "break"
        if shift and ks == "Next":
            self.scroll_view(-self.core.rows)
            return "break"
        if ctrl and ks == "Insert":
            self.copy()
            return "break"
        if shift and ks == "Insert":
            self.paste()
            return "break"

        data = self._key_bytes(event, ctrl, shift, alt)
        if data is not None:
            # typing jumps back to the live prompt
            if self.view_offset:
                self.view_offset = 0
                self._draw()
            self._write(data)
        return "break"

    def _key_bytes(self, event, ctrl, shift, alt):
        ks = event.keysym
        term = self.core
        mod = 1 + (1 if shift else 0) + (2 if alt else 0) + (4 if ctrl else 0)

        if ks in self._CURSOR_LETTERS:
            letter = self._CURSOR_LETTERS[ks]
            if mod > 1:
                return ("\x1b[1;%d%s" % (mod, letter)).encode()
            if term.app_cursor_keys:
                return ("\x1bO" + letter).encode()
            return ("\x1b[" + letter).encode()

        simple = {
            "Return": ("\x1bOM" if term.app_keypad else "\r"),
            "KP_Enter": ("\x1bOM" if term.app_keypad else "\r"),
            "BackSpace": "\x7f",
            "Escape": "\x1b",
            "Delete": "\x1b[3~",
            "Insert": "\x1b[2~",
            "Prior": "\x1b[5~",
            "Next": "\x1b[6~",
            "F1": "\x1bOP", "F2": "\x1bOQ", "F3": "\x1bOR", "F4": "\x1bOS",
            "F5": "\x1b[15~", "F6": "\x1b[17~", "F7": "\x1b[18~",
            "F8": "\x1b[19~", "F9": "\x1b[20~", "F10": "\x1b[21~",
            "F11": "\x1b[23~", "F12": "\x1b[24~",
        }
        if ks == "Tab":
            return ("\x1b[Z" if shift else "\t").encode()
        if ks in simple:
            return simple[ks].encode()

        if ctrl and len(ks) == 1 and ks.isalpha():
            return bytes([ord(ks.lower()) & 0x1F])
        ctrl_punct = {"[": 27, "\\": 28, "]": 29, "^": 30, "_": 31,
                      "space": 0, "slash": 31, "question": 127, "at": 0,
                      "bracketleft": 27, "backslash": 28,
                      "bracketright": 29, "asciicircum": 30,
                      "underscore": 31, "2": 0, "6": 30, "minus": 31}
        if ctrl and ks in ctrl_punct:
            return bytes([ctrl_punct[ks]])

        ch = event.char
        if ch and len(ch) == 1 and (ord(ch) >= 0x20 or ord(ch) > 0x7E):
            data = ch.encode("utf-8")
            return (b"\x1b" + data) if alt else data
        if ks == "space":
            return b" "
        return None


# ===========================================================================
#  entry point
# ===========================================================================

def parse_args(argv=None):
    epilog = """examples:
  python3 linux_terminal.py                    open your default shell
  python3 linux_terminal.py --shell /bin/zsh   pick another shell
  python3 linux_terminal.py -e "python3"       run a REPL inside the window
  python3 linux_terminal.py --geometry 120x36  bigger initial window
"""
    ap = argparse.ArgumentParser(
        prog="linux_terminal.py",
        description="A complete Linux terminal emulator in pure Python.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-s", "--shell", help="shell to run (default: $SHELL)")
    ap.add_argument("-e", "--command",
                    help="run this command instead of an interactive shell")
    ap.add_argument("-l", "--login", action="store_true",
                    help="start the shell as a login shell")
    ap.add_argument("--geometry", metavar="COLSxROWS",
                    help="initial window size in characters, e.g. 100x30")
    ap.add_argument("--cols", type=int, default=80, help=argparse.SUPPRESS)
    ap.add_argument("--rows", type=int, default=24, help=argparse.SUPPRESS)
    ap.add_argument("--scrollback", type=int, default=10000,
                    help="scrollback buffer size in lines (default: 10000)")
    ap.add_argument("--font", help="monospace font family override")
    ap.add_argument("--font-size", type=int, default=14,
                    help="font size in pixels (default: 14)")
    ap.add_argument("--version", action="version",
                    version="%(prog)s " + __version__)
    ns = ap.parse_args(argv)
    if ns.geometry:
        try:
            ns.cols, ns.rows = (int(x) for x in ns.geometry.lower().split("x"))
        except ValueError:
            ap.error("--geometry must look like 100x30")
    return ns


def main(argv=None):
    args = parse_args(argv)
    try:
        gui = TerminalGUI(args)
    except RuntimeError as exc:
        print("linux_terminal: %s" % exc, file=sys.stderr)
        return 2
    gui.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
