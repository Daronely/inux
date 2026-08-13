#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for the headless terminal core in linux_terminal.py.

Run with:   python3 -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linux_terminal import (Terminal, Style, DEC_SPECIAL, PALETTE_256,
                            DEFAULT_FG, DEFAULT_BG)


def text_of(line):
    # skip the continuation cell of double-width glyphs
    return "".join(c.char if c.char else " " for c in line if c.wide != 2)


class Base(unittest.TestCase):
    def new(self, cols=10, rows=4, scrollback=100):
        return Terminal(cols=cols, rows=rows, scrollback=scrollback)


class TestPlainText(Base):
    def test_plain_text_and_cursor(self):
        t = self.new()
        t.feed(b"hello")
        self.assertEqual(text_of(t.screen[0]), "hello     ")
        self.assertEqual((t.cx, t.cy), (5, 0))

    def test_newline_cr_lf(self):
        t = self.new()
        t.feed(b"ab\r\ncd")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "ab")
        self.assertEqual(text_of(t.screen[1]).rstrip(), "cd")
        self.assertEqual((t.cx, t.cy), (2, 1))

    def test_lf_keeps_column_without_cr(self):
        t = self.new()
        t.feed(b"ab\nZ")
        # LF alone moves down but keeps the column (col 2)
        self.assertEqual(t.screen[1][2].char, "Z")

    def test_backspace(self):
        t = self.new()
        t.feed(b"abc\x08\x08X")
        self.assertEqual(t.screen[0][1].char, "X")
        self.assertEqual(t.cx, 2)

    def test_backspace_at_zero_stays(self):
        t = self.new()
        t.feed(b"\x08\x08")
        self.assertEqual(t.cx, 0)

    def test_tab_default_stops(self):
        t = self.new(cols=20)
        t.feed(b"a\tb")
        self.assertEqual(t.cx, 9)
        self.assertEqual(t.screen[0][8].char, "b")

    def test_tab_clamps_at_right_edge(self):
        t = self.new(cols=5)
        t.feed(b"\t\t\t")
        self.assertEqual(t.cx, 4)

    def test_nel_ind_ri(self):
        t = self.new()
        t.feed(b"\x1bE\x1bE")          # NEL twice
        self.assertEqual((t.cx, t.cy), (0, 2))
        t.feed(b"\x1bM")                 # RI
        self.assertEqual((t.cx, t.cy), (0, 1))
        t.feed(b"\x1bD")                 # IND
        self.assertEqual((t.cx, t.cy), (0, 2))

    def test_utf8(self):
        t = self.new(cols=40)
        t.feed("سلام λ 😀".encode("utf-8"))
        self.assertEqual(text_of(t.screen[0]).rstrip(), "سلام λ 😀")

    def test_utf8_split_across_chunks(self):
        t = self.new(cols=40)
        data = "😀".encode("utf-8")
        for i in range(len(data)):
            t.feed(data[i:i + 1])
        self.assertEqual(text_of(t.screen[0])[0], "😀")

    def test_combining_char_merges(self):
        t = self.new(cols=20)
        # "e" + COMBINING ACUTE ACCENT (U+0301) -> one screen cell
        t.feed("e\u0301".encode("utf-8"))
        self.assertEqual(text_of(t.screen[0]).rstrip(), "e\u0301")
        self.assertEqual(t.cx, 1)

    def test_wide_char_occupies_two_cells(self):
        t = self.new(cols=10)
        t.feed("中x".encode("utf-8"))
        line = t.screen[0]
        self.assertEqual(line[0].char, "中")
        self.assertEqual(line[0].wide, 1)
        self.assertEqual(line[1].wide, 2)
        self.assertEqual(line[2].char, "x")
        self.assertEqual(t.cx, 3)


class TestWrapScroll(Base):
    def test_wrap_pending_then_wrap(self):
        t = self.new(cols=4, rows=5)
        t.feed(b"abcd")                      # fills row 0, cursor parked
        self.assertEqual((t.cx, t.cy), (3, 0))
        t.feed(b"e")                         # should wrap to row 1 col 0
        self.assertEqual(t.screen[1][0].char, "e")
        self.assertEqual((t.cx, t.cy), (1, 1))

    def test_wrap_mode_off_overwrites_last_cell(self):
        t = self.new(cols=4, rows=5)
        t.feed(b"\x1b[?7l")                  # DECAWM off
        t.feed(b"abcdef")
        self.assertEqual(text_of(t.screen[0]), "abcf")
        self.assertEqual(t.cy, 0)

    def test_wrap_mode_toggle_back_on(self):
        t = self.new(cols=4, rows=5)
        t.feed(b"\x1b[?7l\x1b[?7h")
        t.feed(b"abcde")
        self.assertEqual(t.screen[1][0].char, "e")

    def test_scroll_into_history(self):
        t = self.new(cols=10, rows=3, scrollback=50)
        for i in range(6):
            t.feed(("line%d\r\n" % i).encode())
        t.feed(b"end")
        self.assertEqual(len(t.history), 4)
        self.assertEqual(text_of(t.history[0]).rstrip(), "line0")
        self.assertEqual(text_of(t.history[3]).rstrip(), "line3")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "line4")
        self.assertEqual(text_of(t.screen[2]).rstrip(), "end")

    def test_history_trim(self):
        t = self.new(cols=10, rows=2, scrollback=5)
        for i in range(20):
            t.feed(b"%02d\r\n" % i)
        t.feed(b"X")
        self.assertLessEqual(len(t.history), 5)
        self.assertTrue(t.history_trimmed)

    def test_alt_screen_no_history(self):
        t = self.new(cols=10, rows=3)
        # history growth must pause while the alt screen is up
        t.feed(b"\x1b[?1049h")
        for i in range(6):
            t.feed(b"x\r\n")
        t.feed(b"y")
        self.assertEqual(len(t.history), 0)
        t.feed(b"\x1b[?1049l")


class TestCursorAddressing(Base):
    def test_cup_and_cha(self):
        t = self.new(cols=20, rows=5)
        t.feed(b"\x1b[3;5HX")
        self.assertEqual((t.cx, t.cy), (5, 2))
        self.assertEqual(t.screen[2][4].char, "X")
        t.feed(b"\x1b[1GY")
        self.assertEqual(t.cx, 1)
        t.feed(b"\x1b[2d")
        self.assertEqual(t.cy, 1)

    def test_cup_clamped(self):
        t = self.new(cols=10, rows=4)
        t.feed(b"\x1b[999;999H")
        self.assertEqual((t.cx, t.cy), (9, 3))

    def test_cuu_cud_cuf_cub(self):
        t = self.new()
        t.feed(b"\x1b[2;2H")
        t.feed(b"\x1b[A")                      # up
        self.assertEqual((t.cx, t.cy), (1, 0))
        t.feed(b"\x1b[10A")                    # clamp top
        self.assertEqual(t.cy, 0)
        t.feed(b"\x1b[10B")                    # down clamped
        self.assertEqual(t.cy, 3)
        t.feed(b"\x1b[3C\x1b[2D")
        self.assertEqual(t.cx, 2)

    def test_save_restore_via_esc7_8(self):
        t = self.new()
        t.feed(b"\x1b[2;3H\x1b7\x1b[1;1H\x1b8")
        self.assertEqual((t.cx, t.cy), (2, 1))

    def test_save_restore_via_csi_s_u(self):
        t = self.new()
        t.feed(b"\x1b[3;4H\x1b[s\x1b[1;1H\x1b[u")
        self.assertEqual((t.cx, t.cy), (3, 2))

    def test_cursor_visibility_mode(self):
        t = self.new()
        t.feed(b"\x1b[?25l")
        self.assertFalse(t.cursor_visible)
        t.feed(b"\x1b[?25h")
        self.assertTrue(t.cursor_visible)

    def test_home_end_clears_wrap_pending(self):
        t = self.new(cols=3, rows=3)
        t.feed(b"abc")                         # wrap pending at (2,0)
        t.feed(b"\x1b[H")                      # home
        t.feed(b"Z")
        self.assertEqual(t.screen[0][0].char, "Z")


class TestEditing(Base):
    def test_ich_dch_ech(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"abcdef")
        t.feed(b"\x1b[1;3H\x1b[2@")            # insert 2 blanks at col 3
        self.assertEqual(text_of(t.screen[0]), "ab  cdef  ")
        t.feed(b"\x1b[1;3H\x1b[1P")            # delete 1 char -> "ab cdef"
        self.assertEqual(text_of(t.screen[0]).rstrip(), "ab cdef")
        t.feed(b"\x1b[1;3H\x1b[2X")            # erase 2 chars (incl. 'c')
        self.assertEqual(text_of(t.screen[0]), "ab  def   ")
        self.assertEqual((t.cx, t.cy), (2, 0))  # ECH doesn't move cursor

    def test_il_dl(self):
        t = self.new(cols=10, rows=4)
        for i in range(3):
            t.feed(b"r%d\r\n" % i)
        t.feed(b"\x1b[H")                       # home
        t.feed(b"\x1b[L")                       # insert line at top
        self.assertEqual(text_of(t.screen[0]).strip(), "")
        self.assertEqual(text_of(t.screen[1]).rstrip(), "r0")
        t.feed(b"\x1b[2;1H\x1b[M")              # delete line 2
        self.assertEqual(text_of(t.screen[1]).rstrip(), "r1")

    def test_insert_mode(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"abcd")
        t.feed(b"\x1b[4h\x1b[1;2HXY\x1b[4l")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "aXYbcd")

    def test_rep(self):
        t = self.new(cols=20, rows=3)
        t.feed(b"a\x1b[4b")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "aaaaa")

    def test_el_variants(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"0123456789")
        t.feed(b"\x1b[1;5H\x1b[K")              # EL0 from col5(cur idx4)
        self.assertEqual(text_of(t.screen[0]).rstrip(), "0123")
        t.feed(b"\x1b[H0000000000\x1b[1;6H\x1b[1K")
        # EL1 erases BOL -> cursor (index 5), cells 6..9 survive
        self.assertEqual(text_of(t.screen[0]).strip(), "0000")
        t.feed(b"\x1b[H0123456789\x1b[2K")
        self.assertEqual(text_of(t.screen[0]).strip(), "")

    def test_ed_variants(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[2;5H")
        t.feed(b"\x1b[2J")                       # clear all
        self.assertTrue(all(not text_of(r).strip() for r in t.screen))
        self.assertEqual((t.cx, t.cy), (4, 1))   # ED doesn't move cursor
        for i in range(6):
            t.feed(b"x\r\n")
        t.feed(b"\x1b[3J")                       # also nukes scrollback
        self.assertEqual(len(t.history), 0)

    def test_erase_uses_pen_background(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[41m   \x1b[K\x1b[0m")
        for c in t.screen[0][:4]:
            self.assertEqual(c.style.bg, 1)

    def test_tbc(self):
        t = self.new(cols=20, rows=3)
        t.feed(b"\x1b[3g\t")
        self.assertEqual(t.cx, 19)               # no stops left -> clamp


class TestSgr(Base):
    def test_basic_colors(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[1;31mR\x1b[0mD")
        r = t.screen[0][0]
        self.assertTrue(r.style.bold)
        self.assertEqual(r.style.fg, 1)
        d = t.screen[0][1]
        self.assertEqual(d.style, Style())

    def test_default_fg_bg(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[37;44mA\x1b[39;49mB")
        self.assertEqual(t.screen[0][0].style.fg, 7)
        self.assertEqual(t.screen[0][0].style.bg, 4)
        self.assertIsNone(t.screen[0][1].style.fg)
        self.assertIsNone(t.screen[0][1].style.bg)

    def test_256_and_truecolor(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[38;5;201mA\x1b[48;2;10;20;30mB")
        self.assertEqual(t.screen[0][0].style.fg, 201)
        self.assertEqual(t.screen[0][1].style.bg, ("rgb", 10, 20, 30))

    def test_colon_subparams(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[38:2::1:2:3mA")
        self.assertEqual(t.screen[0][0].style.fg, ("rgb", 1, 2, 3))

    def test_bright_colors(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[91;102mA")
        self.assertEqual(t.screen[0][0].style.fg, 9)
        self.assertEqual(t.screen[0][0].style.bg, 10)

    def test_styles_flags_and_reset(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[3;4;5;7;9mA\x1b[23;24;25;27;29mB")
        a, b = t.screen[0][0].style, t.screen[0][1].style
        self.assertTrue(a.italic and a.underline and a.blink
                        and a.reverse and a.strike)
        self.assertFalse(b.italic or b.underline or b.blink
                         or b.reverse or b.strike)

    def test_invisible(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[8mA")
        self.assertTrue(t.screen[0][0].style.invisible)

    def test_empty_params_reset(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[31m\x1b[mA")
        self.assertIsNone(t.screen[0][0].style.fg)


class TestRegionsAndModes(Base):
    def test_decstbm_scrolls_inside_region(self):
        t = self.new(cols=10, rows=5)
        t.feed(b"\x1b[2;4r")                    # region rows 2..4 (1-based)
        t.feed(b"\x1b[2;1H")                    # go to region top
        for i in range(6):
            t.feed(b"N%d\r\n" % i)
        t.feed(b"Z")
        top = text_of(t.screen[0]).strip()
        self.assertEqual(top, "")               # row 1 untouched
        # 6 lines into a 3-line region -> last two survive + the final
        # newline scrolls once more (standard xterm behaviour)
        self.assertEqual(text_of(t.screen[1]).rstrip(), "N4")
        self.assertEqual(text_of(t.screen[2]).rstrip(), "N5")
        self.assertEqual(text_of(t.screen[3]).rstrip(), "Z")
        self.assertEqual(text_of(t.screen[4]).strip(), "")  # row 5 untouched
        self.assertEqual(len(t.history), 0)     # region scroll => no history

    def test_fullscreen_region_scroll_feeds_history(self):
        t = self.new(cols=10, rows=3)
        for i in range(5):
            t.feed(b"%d\r\n" % i)
        self.assertEqual(len(t.history), 3)

    def test_origin_mode(self):
        t = self.new(cols=10, rows=5)
        t.feed(b"\x1b[2;4r\x1b[?6h")
        t.feed(b"\x1b[1;1HX")                   # home == region top
        self.assertEqual(t.cy, 1)
        t.feed(b"\x1b[?6l\x1b[1;1HY")
        self.assertEqual(t.cy, 0)

    def test_lnm(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[20h")
        t.feed(b"ab\ncd")
        self.assertEqual(t.screen[1][0].char, "c")   # LF implied CR
        t.feed(b"\x1b[20l")

    def test_app_cursor_keys_flag(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[?1h")
        self.assertTrue(t.app_cursor_keys)
        t.feed(b"\x1b[?1l")
        self.assertFalse(t.app_cursor_keys)

    def test_bracketed_paste_flag(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[?2004h")
        self.assertTrue(t.bracketed_paste)
        t.feed(b"\x1b[?2004l")
        self.assertFalse(t.bracketed_paste)


class TestAltScreen(Base):
    def test_alt_screen_roundtrip(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"MAIN")
        t.feed(b"\x1b[?1049h")
        self.assertTrue(t.use_alt)
        self.assertEqual(text_of(t.screen[0]).strip(), "")
        t.feed(b"ALT")
        t.feed(b"\x1b[?1049l")
        self.assertFalse(t.use_alt)
        self.assertEqual(text_of(t.screen[0]).rstrip(), "MAIN")
        self.assertEqual(t.cx, 4)               # cursor restored by 1049

    def test_alt_47_keeps_main(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"M\x1b[?47hA\x1b[?47l")
        self.assertFalse(t.use_alt)
        self.assertEqual(t.screen[0][0].char, "M")


class TestCharsetsAndMisc(Base):
    def test_dec_graphics(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b(0q\x1b(B")
        self.assertEqual(t.screen[0][0].char, "─")

    def test_shift_in_out(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b)0\x0eq\x0f")
        self.assertEqual(t.screen[0][0].char, DEC_SPECIAL["q"])

    def test_decaln(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b#8")
        self.assertTrue(all(text_of(r) == "E" * 10 for r in t.screen))

    def test_ris_reset(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"junk\x1b[31m\x1b[2;2H\x1bc")
        self.assertEqual((t.cx, t.cy), (0, 0))
        self.assertEqual(t.pen, Style())
        self.assertTrue(all(not text_of(r).strip() for r in t.screen))

    def test_bell_event(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x07")
        ev = t.take_events()
        self.assertIn(("bell", None), ev)

    def test_osc_title_bel_and_st(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b]0;my title\x07")
        self.assertEqual(t.title, "my title")
        t.feed(b"\x1b]2;other\x1b\\")
        self.assertEqual(t.title, "other")
        ev = t.take_events()
        self.assertIn(("title", "my title"), ev)
        self.assertIn(("title", "other"), ev)

    def test_osc52_clipboard(self):
        import base64 as b64
        t = self.new(cols=10, rows=3)
        payload = b64.b64encode("hello".encode()).decode()
        t.feed(("\x1b]52;c;%s\x07" % payload).encode())
        self.assertIn(("clipboard", "hello"), t.take_events())

    def test_dsr_responses(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[2;3H\x1b[6n\x1b[5n\x1b[c")
        resp = t.take_responses()
        self.assertIn(b"\x1b[2;3R", resp)
        self.assertIn(b"\x1b[0n", resp)
        self.assertIn(b"\x1b[?1;2c", resp)
        self.assertEqual(t.take_responses(), b"")

    def test_secondary_da_and_window_size(self):
        t = self.new(cols=12, rows=6)
        t.feed(b"\x1b[>c\x1b[18t")
        resp = t.take_responses()
        self.assertIn(b"\x1b[>1;10;0c", resp)
        self.assertIn(b"\x1b[8;6;12t", resp)

    def test_dcs_is_swallowed(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1bPq#0;2;0;0;0#1;2;100;0;0\x1b\\ok")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "ok")

    def test_malformed_csi_does_not_crash(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"\x1b[;;;m\x1b[9999999999;1H\x1b[?;h\x1b[mzz")
        t.feed(b"fine")
        # the absurd CUP is clamped to the last row; "zz" + "fine" land there
        self.assertIn("fine", text_of(t.screen[t.rows - 1]))


class TestResize(Base):
    def test_grow_rows_pulls_history_back(self):
        t = self.new(cols=10, rows=3)
        for i in range(5):
            t.feed(b"L%d\r\n" % i)
        hist_before = len(t.history)
        t.resize(10, 6)
        self.assertEqual(t.rows, 6)
        self.assertLess(len(t.history), hist_before)   # pulled back
        joined = [text_of(r) for r in t.screen]
        self.assertTrue(any("L4" in l for l in joined))

    def test_shrink_rows_pushes_to_history(self):
        t = self.new(cols=10, rows=5)
        t.feed(b"\x1b[5;1H")                   # cursor on last row
        t.feed(b"bottom")
        t.resize(10, 2)
        self.assertEqual(t.rows, 2)
        self.assertGreaterEqual(len(t.history), 3)
        self.assertTrue(any("bottom" in text_of(r) for r in t.screen))

    def test_resize_cols(self):
        t = self.new(cols=10, rows=3)
        t.feed(b"0123456789")
        t.resize(5, 3)
        self.assertEqual(text_of(t.screen[0]), "01234")
        t.resize(12, 3)
        self.assertEqual(len(t.screen[0]), 12)

    def test_resize_clamps_cursor(self):
        t = self.new(cols=10, rows=5)
        t.feed(b"\x1b[5;9H")
        t.resize(4, 2)
        self.assertLessEqual(t.cx, 3)
        self.assertLessEqual(t.cy, 1)


class TestRealWorldStreams(Base):
    def test_colored_ls_like_stream(self):
        t = self.new(cols=40, rows=6)
        t.feed(b"\x1b[0m\x1b[01;34mbin\x1b[0m  \x1b[01;32mrun.sh\x1b[0m\r\n")
        t.feed(b"-rw-r--r-- 1 user group 12K\r\n")
        row0 = t.screen[0]
        self.assertTrue(row0[0].style.bold)
        self.assertEqual(row0[0].style.fg, 4)
        self.assertEqual(row0[6].style.fg, 2)
        self.assertEqual(text_of(t.screen[1])[:10], "-rw-r--r--")

    def test_prompt_redraw_cycle(self):
        # emulate readline repainting a prompt on one line
        t = self.new(cols=10, rows=3)
        t.feed(b"$ ls\x1b[4D\x1b[K$ l")
        self.assertEqual(text_of(t.screen[0]).rstrip(), "$ l")
        self.assertEqual(t.cx, 3)

    def test_progress_bar_carriage_return(self):
        t = self.new(cols=20, rows=3)
        for i in (10, 55, 100):
            t.feed(("\r[%3d%%]" % i).encode())
        self.assertIn("[100%]", text_of(t.screen[0]))

    def test_htop_style_cursor_addressing(self):
        t = self.new(cols=12, rows=4)
        t.feed(b"\x1b[?1049h\x1b[H\x1b[2J")
        for r in range(1, 5):
            t.feed(("\x1b[%d;1Hrow%d" % (r, r)).encode())
        t.feed(b"\x1b[?1049l")
        self.assertTrue(all(not text_of(r).strip() for r in t.screen))

    def test_vim_typical_exit(self):
        t = self.new(cols=20, rows=4)
        t.feed(b"before\r\n")
        t.feed(b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")
        t.feed(b"~ VIM BUFFER ~")
        t.feed(b"\x1b[?25h\x1b[?1049l")
        self.assertFalse(t.use_alt)
        self.assertEqual(text_of(t.screen[0]).rstrip(), "before")


class TestPalette(unittest.TestCase):
    def test_palette_size_and_edges(self):
        self.assertEqual(len(PALETTE_256), 256)
        self.assertEqual(PALETTE_256[0], "#000000")
        self.assertEqual(PALETTE_256[15], "#FFFFFF")
        self.assertEqual(PALETTE_256[16], "#000000")
        self.assertEqual(PALETTE_256[231], "#ffffff")
        self.assertEqual(PALETTE_256[255], "#eeeeee")


if __name__ == "__main__":
    unittest.main()
