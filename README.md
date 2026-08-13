# 🖥️ Linux Terminal Emulator (pure Python)

**فارسی →** [README.fa.md](README.fa.md)

A complete, real Linux terminal in a **single Python file**. Double-click
`linux_terminal.py` (or run it) and a window pops up that is *not* a fake
shell — it spawns your real shell (`bash`, `zsh`, …) inside a genuine POSIX
**pseudo-terminal (PTY)** and renders everything with a built-in
**VT100/xterm-compatible** ANSI engine.

Anything you can do in a normal Linux CMD works here: colors, tab completion,
`Ctrl+C` / `Ctrl+Z` / `Ctrl+D`, arrow-key history, and even full-screen
programs like **vim, nano, less, top/htop, ssh and tmux**.

Zero third-party dependencies — **standard library only**.

---

## ✨ Features

### Emulation
- Real PTY-backed shell (forks `bash`/`$SHELL` with a proper session & controlling TTY)
- VT100 / xterm escape-sequence engine written from scratch:
  - SGR styles: bold, dim, italic, underline, blink, reverse, invisible, strikethrough
  - **16 / 256 / 24-bit true-color** palettes (`38;5;n`, `38;2;r;g;b`, colon sub-parameters)
  - Cursor addressing, scroll regions (`DECSTBM`), insert/delete lines & chars,
    erase in line/display, tab stops, auto-wrap mode, insert mode, origin mode
  - **Alternate screen buffer** (`CSI ?1049h/l`) → vim / less / htop / tmux work correctly
  - DEC line-drawing charset (box drawing in TUIs)
  - DA / DSR device-status answers, window-title (OSC 0/1/2), clipboard (OSC 52),
    bracketed paste, application cursor keys / keypad, `SIGWINCH` on resize
- Full **UTF-8** (incremental decoder), combining characters & double-width (CJK) glyphs
- **Scrollback buffer** (configurable, default 10 000 lines)

### Interface
- Smooth rendering on a `tkinter` canvas with styled-text run batching
- Mouse selection, double-click word / triple-click line select, right-click menu
- Mouse-wheel & scrollbar navigation, Shift+PageUp/PageDown
- Paste via `Ctrl+Shift+V`, middle mouse button or the menu (bracketed-paste aware)
- Copy via `Ctrl+Shift+C` / menu; "Select All" support
- Font zoom with `Ctrl+Shift +` / `Ctrl+Shift -`
- Live window title from the running program, bell support
- Resizing the window resizes the terminal (and notifies the shell via `SIGWINCH`)

---

## 🚀 Quick start

Requirements: **Python 3.8+** on Linux/macOS (on Windows: use WSL) with
**tkinter** installed:

| Distro          | Install tkinter                        |
|-----------------|----------------------------------------|
| Debian / Ubuntu | `sudo apt install python3-tk`          |
| Fedora / RHEL   | `sudo dnf install python3-tkinter`     |
| Arch            | `sudo pacman -S tk`                    |
| macOS           | `brew install python-tk` *(or use the python.org installer)* |

Then:

```bash
python3 linux_terminal.py          # opens your default $SHELL
./run.sh                           # same thing via the launcher
```

### Command-line options

```
python3 linux_terminal.py --shell /bin/zsh      # choose the shell
python3 linux_terminal.py -l                    # run it as a login shell
python3 linux_terminal.py -e "htop"             # run a command, window stays open
python3 linux_terminal.py --geometry 120x36     # initial size in characters
python3 linux_terminal.py --font "JetBrains Mono" --font-size 16
python3 linux_terminal.py --scrollback 50000
python3 linux_terminal.py --help                # full help
```

### ⌨️ Keyboard shortcuts

| Shortcut             | Action                                   |
|----------------------|------------------------------------------|
| `Ctrl+Shift+C`       | Copy selection                           |
| `Ctrl+Shift+V`       | Paste (bracketed-paste aware)            |
| `Ctrl+Shift` +`+`/`−`| Zoom font in / out                       |
| `Ctrl+Shift+Q`       | Quit                                     |
| `Shift+PageUp/Down`  | Scroll one page up / down                |
| `Shift+Insert`       | Paste · `Ctrl+Insert` → copy             |
| Mouse wheel          | Scroll through scrollback                |
| Right click          | Context menu (copy / paste / select-all…) |

---

## 🧠 How it works

```
┌────────────┐  keys   ┌──────────────┐  bytes  ┌─────────────┐
│  tkinter   │────────▶│  PTY master  │────────▶│  real bash  │
│  GUI layer │◀────────│  (posix pty) │◀────────│  / your app │
└─────┬──────┘  render └──────────────┘  output └─────────────┘
      │  ▲
      ▼  │ feed(bytes)
┌───────────────────────────────────────────┐
│  Terminal core (GUI-free, fully unit-     │
│  tested): UTF-8 decoder → ANSI/VT100      │
│  parser → cell grid + scrollback          │
└───────────────────────────────────────────┘
```

The project is deliberately **one self-contained file** (`linux_terminal.py`).
Its lower half — the terminal *core*: screen buffer, escape-sequence parser,
scroll regions, alternate screen, colors — has *no tkinter import* at all, so
it runs headless and is covered by an extensive unit-test suite
(70 tests, `tests/test_linux_terminal.py`).

## ✅ Running the tests

```bash
python3 -m unittest discover -s tests -v
```

The core is also integration-tested against a real `bash` process driven
through a real PTY (colors, arithmetic prompts, `ls --color`, …).

## 📁 Project layout

```
linux_terminal.py            # the whole emulator (core + GUI + CLI)
tests/test_linux_terminal.py # 70 unit tests for the terminal core
run.sh                       # convenience launcher
README.md                    # this file (English)
README.fa.md                 # مستندات فارسی
LICENSE                      # MIT
```

## ⚠️ Known limitations (by design)

- Right-to-left text (e.g. Persian/Arabic) is displayed glyph-by-glyph
  without shaping — input and storage are correct, only the rendering is
  simplified (same as several minimal terminals).
- Mouse *reporting to applications* (e.g. clicking inside `vim` with
  `set mouse=a`) is not forwarded; mouse gestures are used for selection
  and scrolling instead.
- Some rarely used VTxx features (Tektronix mode, sixel graphics, double-
  height lines) are parsed and safely ignored.

## 🤝 Contributing

Issues and pull requests are welcome. Please make sure
`python3 -m unittest discover -s tests` passes before submitting.

## 📜 License

Released under the **MIT License** — see [LICENSE](LICENSE).
