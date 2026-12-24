#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""dockver — Docker Compose local vs. upstream image version TUI/CLI (ncrush UIUX).

Single-file Docker Compose and standalone container version auditor with an
interactive progressive drill-down terminal UI (Level 0 Overview -> Level 1
Deep-Dive -> Level 2 Action Checkpoints) plus static and JSON CLI modes.
Requires Python 3.8+ and PyYAML; all HTTP, Unix-socket, terminal, and
concurrency primitives use only the Python standard library.

Security & Trust Boundaries:
  - Privileges: Runs strictly unprivileged as the invoking user (typically a
    member of the docker group with read/write access to /var/run/docker.sock);
    never invokes sudo or attempts privilege escalation.
  - Subprocess safety: All subprocess calls use shell=False with explicit argv
    lists (docker, docker compose, docker buildx). Read-only inspection probes
    enforce hard timeouts (10s-25s), and streaming commands disable Compose
    ANSI cursor rewrites via COMPOSE_ANSI=never.
  - File system writes: Strictly read-only on the local filesystem (reads
    Compose YAML files, .env files, and optional ~/.docker/config.json). Never
    modifies Compose files or writes temporary files. Docker daemon mutations
    (image pulls, container recreates/restarts, and image/cache/volume prunes)
    execute only after explicit interactive Level 2 user confirmation.
  - Network egress & privacy: Queries Docker Hub public tag metadata over
    HTTPS (https://hub.docker.com/v2/repositories/{ns}/{repo}/tags/{tag}) with
    default TLS verification and User-Agent 'dockver/<VERSION>', queries
    non-Hub registries via 'docker buildx imagetools inspect', and talks to the
    local Docker Engine over /var/run/docker.sock (GET /system/df and
    POST /images/create). No host telemetry leaves the machine beyond the
    requested image repository and tag identifiers.
  - Secret handling: Optional basic-auth entries from ~/.docker/config.json
    are decoded and re-encoded solely in memory into the X-Registry-Auth HTTP
    header sent to local /var/run/docker.sock; credentials are never logged,
    printed, or exported.

Exit Codes:
  - 0: Normal completion (interactive exit, static render, JSON output,
    --hygiene, --version, or --help).
  - 1: Fatal runtime error (PyYAML missing, target directory does not exist,
    or zero Compose stacks and Docker containers discovered).
  - 2: Invalid CLI arguments (from argparse).
"""

VERSION = "2.9.1"

import argparse
import base64
import http.client
import json
import math
import os
import platform
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import termios
import textwrap
import threading
import time
import tty
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required (sudo apt install python3-yaml)", file=sys.stderr)
    sys.exit(1)

################################################################################
# Colors & Styling (ncrush adaptive dark/light palette — zero theme selector)
################################################################################

THEME_DARK = {
    'RED':       '\033[38;5;203m',
    'GREEN':     '\033[38;5;150m',
    'YELLOW':    '\033[38;5;221m',
    'BLUE':      '\033[38;5;111m',
    'CYAN':      '\033[38;5;117m',
    'MAGENTA':   '\033[38;5;183m',
    'GRAY':      '\033[38;5;245m',
    'DARK_GRAY': '\033[38;5;238m',
    'WHITE':     '\033[39m',
    'BG_SEL':    '\033[48;5;236m',
    'SIG_LO':    28,
    'SIG_HI':    78,
}
THEME_LIGHT = {
    'RED':       '\033[38;5;160m',
    'GREEN':     '\033[38;5;28m',
    'YELLOW':    '\033[38;5;136m',
    'BLUE':      '\033[38;5;25m',
    'CYAN':      '\033[38;5;31m',
    'MAGENTA':   '\033[38;5;127m',
    'GRAY':      '\033[38;5;242m',
    'DARK_GRAY': '\033[38;5;250m',
    'WHITE':     '\033[39m',
    'BG_SEL':    '\033[48;5;254m',
    'SIG_LO':    232,
    'SIG_HI':    168,
}

RED = GREEN = YELLOW = BLUE = CYAN = MAGENTA = GRAY = DARK_GRAY = WHITE = BG_SEL = ''
SIG_LO, SIG_HI = 28, 78
BOLD      = '\033[1m'
DIM       = '\033[2m'
RESET     = '\033[0m'


def supports_truecolor() -> bool:
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Environment variables: TERM_PROGRAM, TERM, COLORTERM.

    Objective:
      Determine whether the active terminal emulator supports 24-bit truecolor
      ANSI SGR sequences (ESC[38;2;r;g;bm) for smooth border-pulse rendering.
      Processing rules:
        1. Immediately return False for macOS Terminal.app (Apple_Terminal) and
           empty or dumb TERM values, which garble 24-bit escapes.
        2. Return True if COLORTERM is 'truecolor' or '24bit'.
        3. Otherwise return True only for known truecolor TERM_PROGRAM values
           (iTerm.app, WezTerm, vscode, ghostty, Alacritty, kitty, Hyper).

    Output:
      - Return (bool): True if 24-bit RGB SGR escapes are safe; False to fall
        back to 256-color grayscale indices.
      - Side Effects: None (pure environment read).

    Example Output:
      True   # COLORTERM='truecolor' on Alacritty
      False  # TERM_PROGRAM='Apple_Terminal'
    """
    if os.environ.get('TERM_PROGRAM') == 'Apple_Terminal' or os.environ.get('TERM', '') in ('', 'dumb'):
        return False
    ct = os.environ.get('COLORTERM', '').lower()
    if ct in ('truecolor', '24bit'):
        return True
    return os.environ.get('TERM_PROGRAM', '') in (
        'iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'Alacritty', 'kitty', 'Hyper',
    )


def _parse_osc11_lum(resp: str):
    """
    Input:
      - Parameters:
          * resp (str): Raw ASCII reply string captured after sending an
            OSC 11 background-color query (e.g. '\\x1b]11;rgb:1010/1010/1010\\x07').
      - External Sources: None.

    Objective:
      Extract normalized RGB channel values from an XTerm OSC 11 color report
      and compute ITU-R BT.709 relative luminance so callers can classify a
      terminal background as light (>= 0.5) or dark (< 0.5).
      Processing rules:
        1. Match 'rgb:<hex>/<hex>/<hex>' (supporting 1-, 2-, 3-, or 4-digit hex
           channel depths).
        2. Normalize each channel against (16 ** len(ch)) - 1 into [0.0, 1.0].
        3. Compute luminance = 0.2126*r + 0.7152*g + 0.0722*b; return None if
           the pattern is absent.

    Output:
      - Return (float | None): Relative luminance in [0.0, 1.0], or None when
        resp contains no valid OSC 11 rgb: payload.
      - Side Effects: None (pure function).

    Example Output:
      1.0    # '\\x1b]11;rgb:ffff/ffff/ffff\\x07'
      0.063  # '\\x1b]11;rgb:1010/1010/1010\\x1b\\\\'
      None   # ''
    """
    m = re.search(r'rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', resp)
    if not m:
        return None
    r, g, b = (int(ch, 16) / max(1, (16 ** len(ch)) - 1) for ch in m.groups())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def detect_terminal_theme(timeout: float = 0.12) -> str:
    """
    Input:
      - Parameters:
          * timeout (float): Maximum seconds to wait for a live OSC 11
            terminal reply (default 0.12; capped at 0.04 inside tmux).
      - External Sources:
          * Environment variables: NCRUSH_THEME, TERM, STY, TMUX, COLORFGBG.
          * Terminal streams / device: sys.stdin, sys.stderr, or /dev/tty
            (raw non-canonical OSC 11 probe when attached to a real TTY).

    Objective:
      Auto-detect whether the user's terminal uses a light or dark background
      without requiring a manual theme flag.
      Processing rules:
        1. Honor explicit NCRUSH_THEME='dark'|'light' override immediately.
        2. Skip live OSC 11 probing when TERM is empty/'dumb' or under bare GNU
           screen (STY without TMUX) to prevent 120ms stalls; cap wait at 40ms
           under tmux.
        3. Query OSC 11 (ESC]11;?BEL) on stdin/stderr or /dev/tty in non-echo,
           non-canonical termios mode, parse luminance via _parse_osc11_lum(),
           and always restore termios settings and close any opened /dev/tty.
        4. On timeout or non-TTY fallback, inspect COLORFGBG background index
           (7, 15, or 244..255 -> 'light'); default safely to 'dark'.

    Output:
      - Return (str): Either 'light' or 'dark'.
      - Side Effects: Temporarily toggles termios flags on stdin or /dev/tty
        and writes the 7-byte OSC 11 query sequence when probing a live TTY;
        restores original termios state in finally.

    Example Output:
      'dark'
      'light'
    """
    # ------------------------------------------------------------------
    # Step 1: Check explicit NCRUSH_THEME override and multiplexer flags
    # ------------------------------------------------------------------
    forced = os.environ.get('NCRUSH_THEME', '').strip().lower()
    if forced in ('dark', 'light'):
        return forced

    term = os.environ.get('TERM', '')
    in_screen = bool(os.environ.get('STY')) or term.startswith('screen')
    in_tmux = bool(os.environ.get('TMUX'))
    eff_timeout = min(timeout, 0.04) if in_tmux else timeout

    # ------------------------------------------------------------------
    # Step 2: Probe live terminal background via OSC 11 when safe
    # ------------------------------------------------------------------
    if term not in ('', 'dumb') and not (in_screen and not in_tmux):
        in_fd = out_fd = None
        close_fd = False
        try:
            if sys.stdin.isatty() and sys.stderr.isatty():
                in_fd, out_fd = sys.stdin.fileno(), sys.stderr.fileno()
            else:
                in_fd = out_fd = os.open('/dev/tty', os.O_RDWR | os.O_NOCTTY)
                close_fd = True
        except OSError:
            in_fd = None

        if in_fd is not None:
            old = None
            try:
                old = termios.tcgetattr(in_fd)
                new = termios.tcgetattr(in_fd)
                new[3] &= ~(termios.ECHO | termios.ICANON)
                new[6][termios.VMIN] = 0
                new[6][termios.VTIME] = 0
                termios.tcsetattr(in_fd, termios.TCSANOW, new)
                os.write(out_fd, b'\033]11;?\007')
                buf = bytearray()
                deadline = time.monotonic() + eff_timeout
                while time.monotonic() < deadline:
                    rem = deadline - time.monotonic()
                    if not select.select([in_fd], [], [], min(0.02, max(0.001, rem)))[0]:
                        if buf and (b'\007' in buf or b'\033\\' in buf):
                            break
                        continue
                    chunk = os.read(in_fd, 256)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b'\007' in buf or b'\033\\' in buf:
                        break
                lum = _parse_osc11_lum(buf.decode('ascii', errors='ignore'))
                if lum is not None:
                    return 'light' if lum >= 0.5 else 'dark'
            except Exception:
                # Fail-open: OSC 11 probing is best-effort; if termios, select,
                # or TTY I/O fails on an exotic terminal, fall back to COLORFGBG.
                pass
            finally:
                if old is not None:
                    try:
                        termios.tcsetattr(in_fd, termios.TCSANOW, old)
                    except Exception:
                        # Fail-open: TTY may have closed mid-probe; ignore
                        # restore errors so process teardown is not aborted.
                        pass
                if close_fd:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass

    # ------------------------------------------------------------------
    # Step 3: Fall back to COLORFGBG environment heuristic or 'dark'
    # ------------------------------------------------------------------
    fgbg = os.environ.get('COLORFGBG', '')
    if ';' in fgbg:
        try:
            bg = int(fgbg.rsplit(';', 1)[-1])
            if bg in (7, 15) or (244 <= bg <= 255):
                return 'light'
        except ValueError:
            pass
    return 'dark'


def apply_ncrush_theme(mode: str = None) -> str:
    """
    Input:
      - Parameters:
          * mode (str | None): Explicit 'dark' or 'light' palette name, or None
            to auto-detect via detect_terminal_theme().
      - External Sources:
          * Module palette dicts: THEME_DARK, THEME_LIGHT.
          * Terminal/environment (indirectly via detect_terminal_theme() when
            mode is None or invalid).

    Objective:
      Bind the module-level ANSI color globals (RED, GREEN, YELLOW, BLUE, CYAN,
      MAGENTA, GRAY, DARK_GRAY, WHITE, BG_SEL) and breathing-signature pulse
      bounds (SIG_LO, SIG_HI) to the selected ncrush adaptive palette.

    Output:
      - Return (str): Active theme mode ('dark' or 'light').
      - Side Effects: Mutates module-level ANSI color constants and SIG_LO /
        SIG_HI globals in place.

    Example Output:
      'dark'
      'light'
    """
    global RED, GREEN, YELLOW, BLUE, CYAN, MAGENTA, GRAY, DARK_GRAY, WHITE, BG_SEL, SIG_LO, SIG_HI
    chosen = mode if mode in ('dark', 'light') else detect_terminal_theme()
    pal = THEME_LIGHT if chosen == 'light' else THEME_DARK
    RED, GREEN, YELLOW = pal['RED'], pal['GREEN'], pal['YELLOW']
    BLUE, CYAN, MAGENTA = pal['BLUE'], pal['CYAN'], pal['MAGENTA']
    GRAY, DARK_GRAY, WHITE, BG_SEL = pal['GRAY'], pal['DARK_GRAY'], pal['WHITE'], pal['BG_SEL']
    SIG_LO, SIG_HI = pal['SIG_LO'], pal['SIG_HI']
    return chosen


apply_ncrush_theme('dark')

ANSI_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')
COMPOSE_CANDIDATES = ('compose.yaml', 'compose.yml', 'docker-compose.yml', 'docker-compose.yaml')
ENV_VAR_RE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}')
SPINNER_FRAMES = ('⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏')


################################################################################
# Strict Terminal Display-Width & Box-Drawing Primitives
################################################################################

def char_width(ch: str) -> int:
    """
    Input:
      - Parameters:
          * ch (str): Single Unicode code point (length-1 string).
      - External Sources:
          * Python stdlib Unicode database: unicodedata.combining(),
            unicodedata.east_asian_width().

    Objective:
      Compute the exact terminal cell width (0, 1, or 2) of a single character
      so rounded box borders and table columns never drift on combining marks
      or East Asian wide/fullwidth glyphs.

    Output:
      - Return (int): 0 for combining marks, 2 for East Asian 'W'/'F' wide
        characters, and 1 for all standard single-cell characters.
      - Side Effects: None (pure function).

    Example Output:
      1  # char_width('⠋') or char_width('A')
      2  # char_width('日')
      0  # char_width('\\u0301')
    """
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    if ea in ('W', 'F'):
        return 2
    return 1


def vis_len(s: str) -> int:
    """
    Input:
      - Parameters:
          * s (str): Arbitrary string that may contain ANSI SGR escape codes.
      - External Sources:
          * Module regex constant ANSI_RE.

    Objective:
      Calculate the visible terminal column width of an ANSI-styled string by
      stripping CSI escape sequences and summing char_width() across all
      remaining code points.

    Output:
      - Return (int): Non-negative count of terminal cells occupied by s.
      - Side Effects: None (pure function).

    Example Output:
      7   # vis_len('\\033[38;5;150m■ UP\\033[0m') -> 4; vis_len('CURRENT') -> 7
      0   # vis_len('')
    """
    plain = ANSI_RE.sub('', s)
    return sum(char_width(c) for c in plain)


def truncate_ansi(text: str, max_w: int) -> str:
    """
    Input:
      - Parameters:
          * text (str): Plain or ANSI-styled text string.
          * max_w (int): Maximum allowed visible terminal cell width.
      - External Sources:
          * Module constants ANSI_RE, GRAY, RESET.

    Objective:
      Truncate an ANSI-styled string to fit strictly within max_w terminal
      cells without splitting multi-byte escape sequences or leaking open SGR
      colors.
      Processing rules:
        1. Return '' if max_w <= 0, or text unchanged if vis_len(text) <= max_w.
        2. Reserve 2 cells for a gray '..' ellipsis when max_w >= 4.
        3. Stream characters between ANSI_RE matches, preserving escape codes
           while counting visible cell widths via char_width().
        4. Append '{GRAY}..{RESET}' (or RESET when max_w < 4) so styling is
           always cleanly terminated.

    Output:
      - Return (str): Truncated ANSI string whose vis_len() is <= max_w.
      - Side Effects: None (pure function).

    Example Output:
      'ghcr.io/immich-app/i\\033[38;5;245m..\\033[0m'
      ''  # when max_w <= 0
    """
    if max_w <= 0:
        return ''
    if vis_len(text) <= max_w:
        return text
    limit = max(0, max_w - 2) if max_w >= 4 else max_w
    out = []
    vis = 0
    pos = 0
    done = False
    for m in ANSI_RE.finditer(text):
        chunk = text[pos:m.start()]
        for ch in chunk:
            cw = char_width(ch)
            if vis + cw > limit:
                done = True
                break
            out.append(ch)
            vis += cw
        if done:
            break
        out.append(m.group(0))
        pos = m.end()
    if not done:
        for ch in text[pos:]:
            cw = char_width(ch)
            if vis + cw > limit:
                break
            out.append(ch)
            vis += cw
    suffix = f'{GRAY}..{RESET}' if max_w >= 4 else RESET
    return ''.join(out) + suffix


def pad_cell(s: str, width: int, align: str = 'left', bg: str = '') -> str:
    """
    Input:
      - Parameters:
          * s (str): Cell content (plain or ANSI-styled).
          * width (int): Exact target terminal cell width.
          * align (str): Alignment mode ('left', 'right', or 'center'; default 'left').
          * bg (str): Optional ANSI background SGR code applied across the
            entire cell width (default '').
      - External Sources:
          * Module constant RESET.

    Objective:
      Format a single table cell to occupy exactly width visible columns,
      truncating overflow with truncate_ansi(), re-injecting background color
      after any internal RESET sequences when bg is active, and padding with
      spaces according to align.

    Output:
      - Return (str): ANSI string whose vis_len() equals width (for width >= 0).
      - Side Effects: None (pure function).

    Example Output:
      'nginx     '                         # pad_cell('nginx', 10, 'left')
      '     nginx'                         # pad_cell('nginx', 10, 'right')
      '\\033[48;5;236mnginx     \\033[0m'  # with bg=BG_SEL
    """
    if vis_len(s) > width:
        s = truncate_ansi(s, width)
    vlen = vis_len(s)
    pad = max(0, width - vlen)
    if bg:
        s = s.replace(RESET, RESET + bg)
    if align == 'right':
        return f'{bg}{" " * pad}{s}{RESET if bg else ""}'
    if align == 'center':
        lp = pad // 2
        rp = pad - lp
        return f'{bg}{" " * lp}{s}{" " * rp}{RESET if bg else ""}'
    return f'{bg}{s}{" " * pad}{RESET if bg else ""}'


def ncrush_braille(t: float = None, animated: bool = True, truecolor: bool = None) -> str:
    """
    Input:
      - Parameters:
          * t (float | None): Optional monotonic timestamp override in seconds.
          * animated (bool): True for border-toned 8 fps Braille heartbeat
            ('⠋'..'⠏') in interactive mode; False for dim static '⠋'.
          * truecolor (bool | None): Force 24-bit RGB or 256-color fallback
            (auto-detected via supports_truecolor() when None).
      - External Sources:
          * Monotonic clock time.monotonic() and module globals DARK_GRAY,
            SPINNER_FRAMES, SIG_LO, SIG_HI, RESET.

    Objective:
      Render the root ncrush bottom-left Braille border heartbeat ('╰─⠋─...')
      constrained within border luminance (SIG_LO..SIG_HI) using 24-bit RGB
      or automatic 256-color grayscale fallback on Terminal.app.

    Output:
      - Return (str): Single visible-cell ANSI-styled Braille glyph.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;238m⠋\\033[0m'
    """
    if not animated:
        return f'{DARK_GRAY}{SPINNER_FRAMES[0]}{RESET}'
    now = time.monotonic() if t is None else t
    glyph = SPINNER_FRAMES[int(now * 8.0) % len(SPINNER_FRAMES)]
    s = math.sin(-now * 3.0)
    v = max(0, min(255, int(SIG_LO + (SIG_HI - SIG_LO) / (1.0 + math.exp(-5.0 * s)))))
    use_tc = supports_truecolor() if truecolor is None else truecolor
    if use_tc:
        return f'\033[38;2;{v};{v};{v}m{glyph}{RESET}'
    idx = 232 + max(0, min(23, int(round((v - 8) / 10.0))))
    return f'\033[38;5;{idx}m{glyph}{RESET}'


def ncrush_sig(t: float = None, animated: bool = True, truecolor: bool = None) -> str:
    """
    Input:
      - Parameters:
          * t (float | None): Optional phase angle in radians; when None,
            derived from -time.monotonic() * 3.0.
          * animated (bool): If True, compute breathing sigmoid brightness and
            alternate '⬡'/'⬢'; if False, return static dim '⬡' (default True).
          * truecolor (bool | None): Explicit 24-bit override; when None,
            delegates to supports_truecolor().
      - External Sources:
          * Monotonic clock: time.monotonic() (when animated is True and t is None).
          * Module theme globals: DARK_GRAY, RESET, SIG_LO, SIG_HI.
          * Environment variables (indirectly via supports_truecolor() when
            truecolor is None).

    Objective:
      Render the 1-cell ncrush bottom-right border marker ('⬡' / '⬢') whose
      luminance breathes subtly around the box border tone using an nhex.c
      sigmoid curve, automatically falling back to 256-color grayscale indices
      (232..255) on non-truecolor terminals.

    Output:
      - Return (str): ANSI-styled single-cell marker string ('⬡' or '⬢').
      - Side Effects: None (pure function aside from reading monotonic clock).

    Example Output:
      '\\033[38;5;238m⬡\\033[0m'      # animated=False (static mode)
      '\\033[38;2;77;77;77m⬢\\033[0m'  # animated=True, truecolor=True
      '\\033[38;5;239m⬢\\033[0m'       # animated=True, truecolor=False
    """
    if not animated:
        return f'{DARK_GRAY}⬡{RESET}'
    if t is None:
        t = -time.monotonic() * 3.0
    s = math.sin(t)
    v = max(0, min(255, int(SIG_LO + (SIG_HI - SIG_LO) / (1.0 + math.exp(-5.0 * s)))))
    glyph = '⬢' if s > 0 else '⬡'
    use_tc = supports_truecolor() if truecolor is None else truecolor
    if use_tc:
        return f'\033[38;2;{v};{v};{v}m{glyph}{RESET}'
    idx = 232 + max(0, min(23, int(round((v - 8) / 10.0))))
    return f'\033[38;5;{idx}m{glyph}{RESET}'


def render_junction_line(left_widths, right_widths, left_ch, right_ch, fill_ch='─', col=None, indent='  ', sig: bool = False, sig_animated: bool = False):
    """
    Input:
      - Parameters:
          * left_widths (list[int]): Column widths of the row above this border
            (empty list for a top outer border).
          * right_widths (list[int]): Column widths of the row below this border
            (empty list for a bottom outer border).
          * left_ch (str): Left corner/junction character (e.g. '╭', '├', '╰').
          * right_ch (str): Right corner/junction character (e.g. '╮', '┤', '╯').
          * fill_ch (str): Horizontal rule glyph (default '─').
          * col (str | None): Border ANSI color escape (defaults to DARK_GRAY).
          * indent (str): Leading indentation spaces (default '  ').
          * sig (bool): If True, embed the ncrush ⬡/⬢ marker at chars[-2]
            (default False).
          * sig_animated (bool): Passed to ncrush_sig() when sig is True
            (default False).
      - External Sources:
          * Module theme globals: DARK_GRAY, RESET (and ncrush_sig() globals
            when sig is True).

    Objective:
      Draw a pixel-aligned horizontal box-drawing divider that places exact
      T-junctions ('┬', '┴') and cross-junctions ('┼') wherever column dividers
      from the upper and lower rows meet, optionally embedding the signature
      ncrush bottom-right marker.

    Output:
      - Return (str): Complete ANSI-styled border line matching the exact outer
        cell width of the card.
      - Side Effects: None (pure function).

    Example Output:
      '  \\033[38;5;238m╭────────────────────────────────────────────────╮\\033[0m'
      '  \\033[38;5;238m╰──────────────────────────────────────────────\\033[0m\\033[38;5;238m⬡\\033[0m\\033[38;5;238m─╯\\033[0m'
    """
    # ------------------------------------------------------------------
    # Step 1: Compute column divider cut offsets above and below the rule
    # ------------------------------------------------------------------
    if col is None:
        col = DARK_GRAY
    top_cuts = set()
    pos = 0
    for w in left_widths[:-1]:
        pos += w + 2
        top_cuts.add(pos)
        pos += 1

    bot_cuts = set()
    pos = 0
    for w in right_widths[:-1]:
        pos += w + 2
        bot_cuts.add(pos)
        pos += 1

    # ------------------------------------------------------------------
    # Step 2: Assemble horizontal rule glyphs and optional ncrush marker
    # ------------------------------------------------------------------
    total_inner = (
        sum(left_widths) + 2 * len(left_widths) + max(0, len(left_widths) - 1)
        if left_widths
        else sum(right_widths) + 2 * len(right_widths) + max(0, len(right_widths) - 1)
    )

    chars = []
    for i in range(total_inner):
        in_t = i in top_cuts
        in_b = i in bot_cuts
        if in_t and in_b:
            chars.append('┼')
        elif in_t:
            chars.append('┴')
        elif in_b:
            chars.append('┬')
        else:
            chars.append(fill_ch)
    if sig and len(chars) >= 6 and chars[1] == fill_ch and chars[-2] == fill_ch:
        body = (
            f'{chars[0]}{RESET}{ncrush_braille(animated=sig_animated)}{col}'
            f'{"".join(chars[2:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
        )
    elif sig and len(chars) >= 3 and chars[-2] == fill_ch:
        body = f'{"".join(chars[:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
    else:
        body = ''.join(chars)
    return f'{indent}{col}{left_ch}{body}{right_ch}{RESET}'


def find_ncrush_marker(visible_lines: list):
    """
    Input:
      - Parameters:
          * visible_lines (list[str]): Currently rendered terminal lines (in
            top-to-bottom order, possibly containing ANSI SGR escapes).
      - External Sources:
          * Module regex constant ANSI_RE.

    Objective:
      Locate the 1-based terminal (row, col) coordinates of the bottom-most
      visible ncrush box border signature ('─⬡─╯', '─⬢─╯', '-⬡-+', or '-⬢-+')
      so read_key_pulsed() can animate only that single border cell in place
      via CSI CUP without redrawing the full frame or colliding with body/
      footer glyphs.

    Output:
      - Return (tuple[int, int] | None): 1-based (row, col) coordinate pair, or
        None if no box bottom border is visible in the current viewport.
      - Side Effects: None (pure function).

    Example Output:
      (24, 106)
      None
    """
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx]).rstrip()
        for suffix in ('─⬡─╯', '─⬢─╯', '-⬡-+', '-⬢-+'):
            if plain.endswith(suffix):
                pos = len(plain) - 3
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


def find_ncrush_braille(visible_lines: list):
    """
    Input:
      - Parameters:
          * visible_lines (list[str]): Currently rendered terminal lines (in
            top-to-bottom order, possibly containing ANSI SGR escapes).
      - External Sources:
          * Module constants ANSI_RE and SPINNER_FRAMES.

    Objective:
      Locate the 1-based terminal (row, col) coordinates of the bottom-left
      root Braille border glyph ('╰─⠋─...' or '+-⠋-...') so read_key_pulsed()
      animates only that border cell without colliding with body/footer text.

    Output:
      - Return (tuple[int, int] | None): 1-based (row, col) coordinate pair, or
        None if no box bottom border is visible in the current viewport.
      - Side Effects: None (pure function).

    Example Output:
      (24, 5)
      None
    """
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx])
        stripped = plain.lstrip(' ')
        lead = len(plain) - len(stripped)
        if len(stripped) >= 4 and stripped[2] in SPINNER_FRAMES:
            if (stripped.startswith('╰─') and stripped[3] == '─') or (stripped.startswith('+-') and stripped[3] == '-'):
                pos = lead + 2
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


def recenter_scroll(sel_line: int, total_lines: int, avail_h: int, cycle_step: int = 0) -> int:
    """
    Input:
      - Parameters:
          * sel_line (int): 0-based line index of the highlighted row inside
            the rendered screen buffer.
          * total_lines (int): Total rendered line count.
          * avail_h (int): Visible terminal viewport height in rows.
          * cycle_step (int): Consecutive Ctrl+L tap counter (0=center,
            1=top, 2=bottom, modulo 3).
      - External Sources: None.

    Objective:
      Compute the Emacs-style Ctrl+L recenter-top-bottom scroll offset for
      sel_line, cycling center -> top -> bottom on repeated Ctrl+L presses
      and clamping strictly within [0, max(0, total_lines - avail_h)].

    Output:
      - Return (int): Clamped 0-based scroll_offset row index.
      - Side Effects: None (pure function).

    Example Output:
      10
    """
    max_top = max(0, total_lines - avail_h)
    mode = cycle_step % 3
    if mode == 0:
        target = sel_line - (avail_h // 2)
    elif mode == 1:
        target = sel_line - 2
    else:
        target = sel_line - avail_h + 4
    return max(0, min(max_top, target))


def render_keymap_help_view(layout: dict, indent: str = '  '):
    """
    Input:
      - Parameters:
          * layout (dict): Table geometry from compute_layout().
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals CYAN, YELLOW, WHITE, GRAY, DARK_GRAY, BOLD,
            RESET.

    Objective:
      Render the ncrush v1.4.0 boxed Keybindings Reference overlay ('?')
      summarizing Unix/Emacs/less/Vim navigation controls and dockver L0/L1/L2
      hotkeys.

    Output:
      - Return (tuple[list[str], int]): (boxed_lines, sel_line_idx).
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ KEYBOARD SHORTCUTS ... │', ..., '  ╰──...⬡─╯'], 0)
    """
    inner_w = layout['inner_w']
    rows = [
        ('↑ / ↓ · k / j · Ctrl+P / Ctrl+N', 'Move selection cursor one row'),
        ('v / Ctrl+V / Ctrl+F / PgDn',      'Page down (full visible viewport)'),
        ('V / Alt+V / Ctrl+B / PgUp',       'Page up (full visible viewport)'),
        ('d / Ctrl+D · Ctrl+U',             'Half-page down / half-page up'),
        ('g / Home / < · G / End / >',      'Jump to top / jump to bottom'),
        ('Ctrl+L',                          'Recenter (center → top → bottom) + clean redraw'),
        ('Enter · Space / ← / →',           'Drill down (L0→L1→L2) · Fold/expand stack'),
        ('b / Esc / Backspace / ←',         'Step back one level'),
        ('a · c · u · f · r',               'Update All · Cleanup · Updates Only · Failures · Rescan'),
        ('? · q / Ctrl+C',                  'Toggle this help overlay · Quit cleanly'),
    ]
    lines = [
        render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent),
        render_full_span_row(f'{CYAN}{BOLD}KEYBOARD SHORTCUTS{RESET}  {GRAY}— ncrush v1.4.0 Unix / Emacs / less / Vim Keymap{RESET}', inner_w, DARK_GRAY, indent),
        render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent),
    ]
    for keys_s, desc_s in rows:
        lines.append(render_full_span_row(f'  {YELLOW}{keys_s:<33}{RESET}  {WHITE}{desc_s}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(f'{GRAY}Press ?, Esc, Enter, Space, or q to close help.{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, 0


def run_with_spinner(
    label: str,
    fn,
    *args,
    color=None,
    clear_screen: bool = False,
    enabled: bool = True,
    progress: bool = False,
    **kwargs,
):
    """
    Input:
      - Parameters:
          * label (str): Primary status message displayed beside the spinner.
          * fn (callable): Blocking callable to execute in a worker thread.
          * *args: Positional arguments forwarded to fn.
          * color (str | None): ANSI accent escape for spinner and progress bar
            (defaults to CYAN).
          * clear_screen (bool): If True, clears the active screen and renders
            on row 2 (used inside the interactive alternate buffer); if False,
            renders inline on the current line and wipes it on exit.
          * enabled (bool): Master switch; False bypasses animation (e.g. --json).
          * progress (bool): If True, injects an on_progress(pct, detail, done,
            total) callback kwarg into fn.
          * **kwargs: Keyword arguments forwarded to fn.
      - External Sources:
          * Terminal stream & dimensions: sys.stdout (isatty, write, flush),
            shutil.get_terminal_size((80, 24)).
          * Module constants: SPINNER_FRAMES, CYAN, DARK_GRAY, WHITE, GRAY,
            BOLD, RESET.

    Objective:
      Execute a blocking operation concurrently on a daemon worker thread while
      rendering a smooth 10-frame Braille spinner (~12.5 fps), optional 10-cell
      percentage progress bar, and active phase detail on TTY stdout.
      Processing rules:
        1. If enabled is False or stdout is not a TTY, invoke fn(*args, **kwargs)
           synchronously with zero terminal escape output.
        2. Spawn a daemon thread that captures either the return value or any
           BaseException (fail-closed re-raise on the main thread after cleanup).
        3. Loop at 80ms cadence refreshing the single line, adapting the bar to
           narrow terminals (< 72 cols omits the 10-cell bar and keeps pct%).
        4. Always restore the cursor and clear the inline status line in
           finally when clear_screen is False.

    Output:
      - Return (Any): Exact return value produced by fn(*args, **kwargs).
      - Side Effects: Spawns a daemon thread and writes ANSI spinner/progress
        updates plus cursor hide/show escapes to sys.stdout when attached to a
        TTY. Re-raises any exception raised by fn.

    Example Output:
      {'root_dir': None, 'services': [...], 'hygiene': {...}}
    """
    # ------------------------------------------------------------------
    # Step 1: Bypass animation cleanly in non-TTY or disabled modes
    # ------------------------------------------------------------------
    if not enabled or not sys.stdout.isatty():
        return fn(*args, **kwargs)

    if color is None:
        color = CYAN

    # ------------------------------------------------------------------
    # Step 2: Set up thread-safe progress state and launch worker thread
    # ------------------------------------------------------------------
    state = {'pct': None, 'detail': ''}
    state_lock = threading.Lock()
    result, err = [None], [None]
    finished = threading.Event()

    def _report(pct=None, detail=None, done=None, total=None):
        """Input: pct/detail/done/total -> Objective: Update shared spinner progress state safely under state_lock -> Output: None."""
        with state_lock:
            if done is not None and total:
                pct = int(round((done / total) * 100))
            if pct is not None:
                state['pct'] = max(0, min(100, int(pct)))
            if detail is not None:
                state['detail'] = str(detail)

    call_kwargs = dict(kwargs)
    if progress:
        call_kwargs['on_progress'] = _report

    def _worker():
        """Input: closure over fn, args, call_kwargs -> Objective: Run fn and capture return value or BaseException before signaling finished -> Output: None."""
        try:
            result[0] = fn(*args, **call_kwargs)
        except BaseException as exc:
            # Fail-closed: capture every exception (including KeyboardInterrupt
            # or SystemExit) so the main thread restores cursor state before
            # re-raising the exact error.
            err[0] = exc
        finally:
            finished.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    # ------------------------------------------------------------------
    # Step 3: Animate Braille spinner and progress bar until worker finishes
    # ------------------------------------------------------------------
    if clear_screen:
        sys.stdout.write('\033[H\033[J')
    else:
        sys.stdout.write('\033[?25l')

    idx = 0
    try:
        while True:
            frame = SPINNER_FRAMES[idx % len(SPINNER_FRAMES)]
            with state_lock:
                cur_pct = state['pct']
                cur_detail = state['detail']
            cols = shutil.get_terminal_size((80, 24)).columns
            bar_part = ''
            if cur_pct is not None:
                if cols >= 72:
                    filled = int(round((cur_pct / 100.0) * 10))
                    bar_part = f'  {color}{"█" * filled}{DARK_GRAY}{"░" * (10 - filled)}{RESET} {WHITE}{cur_pct:3d}%{RESET}'
                else:
                    bar_part = f'  {WHITE}{cur_pct:3d}%{RESET}'
            detail_part = f'  {GRAY}· {cur_detail}{RESET}' if cur_detail else ''
            if clear_screen:
                raw_line = f'  {color}{BOLD}{frame} {label}{RESET}{bar_part}{detail_part}'
                sys.stdout.write(f'\033[2;1H\033[2K{truncate_ansi(raw_line, max(20, cols - 1))}')
            else:
                raw_line = f'  {color}{BOLD}{frame}{RESET} {label}{bar_part}{detail_part}'
                sys.stdout.write(f'\r\033[2K{truncate_ansi(raw_line, max(20, cols - 1))}')
            sys.stdout.flush()
            if finished.wait(0.08):
                break
            idx += 1
    finally:
        if not clear_screen:
            sys.stdout.write('\033[2K\r\033[?25h')
            sys.stdout.flush()

    # ------------------------------------------------------------------
    # Step 4: Re-raise worker exception if any, else return worker result
    # ------------------------------------------------------------------
    if err[0] is not None:
        raise err[0]
    return result[0]


def render_full_span_row(text: str, total_inner_w: int, col=None, indent='  ', bg: str = '') -> str:
    """
    Input:
      - Parameters:
          * text (str): Row content (plain or ANSI-styled).
          * total_inner_w (int): Exact inner cell width between the left and
            right box borders.
          * col (str | None): Border ANSI color (defaults to DARK_GRAY).
          * indent (str): Leading indentation spaces (default '  ').
          * bg (str): Optional row selection background SGR code (default '').
      - External Sources:
          * Module theme globals: DARK_GRAY, RESET.

    Objective:
      Render a full-width boxed row enclosed by vertical border glyphs ('│')
      with 1 space of inner padding on each side, truncating or right-padding
      text to keep total outer box alignment exact.

    Output:
      - Return (str): ANSI-styled boxed row string of width
        len(indent) + total_inner_w + 2.
      - Side Effects: None (pure function).

    Example Output:
      '  \\033[38;5;238m│\\033[0m DOCKER — 4 services                         \\033[38;5;238m│\\033[0m'
    """
    if col is None:
        col = DARK_GRAY
    content_w = max(0, total_inner_w - 2)
    padded = pad_cell(text, content_w, 'left', bg=bg)
    return f'{indent}{col}│{RESET}{bg} {padded} {RESET if bg else ""}{col}│{RESET}'


def render_grid_row(cells, widths, aligns=None, col=None, indent='  ', selected: bool = False) -> str:
    """
    Input:
      - Parameters:
          * cells (list[str]): Ordered cell text values for one table row.
          * widths (list[int]): Target visible cell width for each column.
          * aligns (list[str] | None): Per-column alignment ('left'/'right'/
            'center'); defaults to 'left' for every column.
          * col (str | None): Border/separator ANSI color (defaults to DARK_GRAY).
          * indent (str): Leading indentation spaces (default '  ').
          * selected (bool): If True, applies BG_SEL highlight across all cells
            and internal column separators (default False).
      - External Sources:
          * Module theme globals: DARK_GRAY, BG_SEL, RESET.

    Objective:
      Render a multi-column boxed table row with 1-space cell padding and
      vertical '│' column dividers, guaranteeing exact column alignment and
      continuous selection highlight background when selected is True.

    Output:
      - Return (str): Complete ANSI-styled table row string.
      - Side Effects: None (pure function).

    Example Output:
      '  \\033[38;5;238m│\\033[0m caddy    \\033[38;5;238m│\\033[0m ● UP   \\033[38;5;238m│\\033[0m 2.11.7 \\033[38;5;238m│\\033[0m 2.11.7 \\033[38;5;238m│\\033[0m ■ CURRENT \\033[38;5;238m│\\033[0m'
    """
    if col is None:
        col = DARK_GRAY
    if aligns is None:
        aligns = ['left'] * len(cells)
    bg = BG_SEL if selected else ''
    sep = f'{RESET}{bg}{col}│{RESET}{bg}' if selected else f'{col}│{RESET}'
    rendered = []
    for c, w, al in zip(cells, widths, aligns):
        c_str = pad_cell(c, w, al, bg=bg)
        rendered.append(f'{bg} {c_str} {RESET if bg else ""}')
    inner = sep.join(rendered)
    return f'{indent}{col}│{RESET}{inner}{col}│{RESET}'


################################################################################
# Compose Discovery & Env Resolution
################################################################################

def load_dotenv(stack_dir: Path) -> dict:
    """
    Input:
      - Parameters:
          * stack_dir (Path): Directory of a Docker Compose stack that may
            contain an optional .env file.
      - External Sources:
          * Process environment: os.environ.
          * File (optional, read-only): <stack_dir>/.env (UTF-8 KEY=VALUE lines).

    Objective:
      Build the effective environment dictionary for variable substitution in a
      Compose file by seeding from os.environ and overlaying KEY=VALUE entries
      from stack_dir/.env (ignoring blank lines and '#' comments, stripping
      surrounding single or double quotes). Fails open on OSError so unreadable
      .env files do not abort stack discovery.

    Output:
      - Return (dict[str, str]): Merged environment mapping.
      - Side Effects: Read-only open/read of <stack_dir>/.env when present.

    Example Output:
      {'PATH': '/usr/bin:/bin', 'APP_VER': '1.2.3'}
    """
    env = dict(os.environ)
    env_file = stack_dir / '.env'
    if not env_file.is_file():
        return env
    try:
        for line in env_file.read_text(encoding='utf-8', errors='ignore').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def expand_vars(val: str, env: dict) -> str:
    """
    Input:
      - Parameters:
          * val (str): Raw string value from a Compose file (e.g. image or
            container_name) potentially containing ${VAR}, ${VAR:-default}, or
            ${VAR-default} expressions.
          * env (dict[str, str]): Effective environment map from load_dotenv().
      - External Sources:
          * Module regex constant ENV_VAR_RE.

    Objective:
      Interpolate Docker Compose shell-style variable references in val so
      version checks inspect the exact image tag and container name Docker
      Compose will deploy. Unset variables without a default remain literal.

    Output:
      - Return (str): Interpolated string.
      - Side Effects: None (pure function).

    Example Output:
      'ghcr.io/app:v2.1.0'  # expand_vars('ghcr.io/app:${TAG}', {'TAG': 'v2.1.0'})
      'ghcr.io/app:latest'  # expand_vars('ghcr.io/app:${MISSING:-latest}', {})
    """
    def repl(m):
        """Input: regex match -> Objective: Resolve ${VAR} or ${VAR:-default} against env -> Output: substituted string."""
        var, default = m.group(1), m.group(2)
        if var in env and env[var] != '':
            return env[var]
        return default if default is not None else m.group(0)
    return ENV_VAR_RE.sub(repl, val)


def _parse_compose_dir(sdir: Path, compose_file: Path = None, stack_name: str = None) -> list:
    """
    Input:
      - Parameters:
          * sdir (Path): Directory housing a Docker Compose stack.
          * compose_file (Path | None): Explicit Compose file path, or None to
            resolve by COMPOSE_CANDIDATES precedence (compose.yaml >
            compose.yml > docker-compose.yml > docker-compose.yaml).
          * stack_name (str | None): Display stack name override (defaults to
            sdir.name).
      - External Sources:
          * Filesystem (read-only): Compose YAML file and optional <sdir>/.env.
          * Module constant COMPOSE_CANDIDATES and yaml.safe_load().

    Objective:
      Parse a single Compose stack directory into normalized service descriptor
      dictionaries ready for local/upstream inspection.
      Processing rules:
        1. Locate the highest-precedence Compose file and load stack .env.
        2. Parse YAML via yaml.safe_load(); on any parse/IO exception, fail
           open with a single synthetic '(parse error)' service item so the
           broken file is surfaced visibly in the UI rather than silently
           dropped.
        3. Emit one normalized dict per service declaring an 'image:' key,
           expanding ${VAR} references in image and container_name.

    Output:
      - Return (list[dict]): List of normalized service descriptors (empty list
        if no Compose file exists in sdir). Keys: id, stack, service,
        container_name, image, compose_file, stack_dir, compose_project,
        standalone, parse_error.
      - Side Effects: Read-only filesystem checks and file reads.

    Example Output:
      [
          {
              'id': 'myapp/web',
              'stack': 'myapp',
              'service': 'web',
              'container_name': 'web_prod',
              'image': 'nginx:1.2.3',
              'compose_file': '/srv/docker/myapp/compose.yaml',
              'stack_dir': '/srv/docker/myapp',
              'compose_project': 'myapp',
              'standalone': False,
              'parse_error': None,
          }
      ]
    """
    # ------------------------------------------------------------------
    # Step 1: Resolve Compose file path and load stack .env variables
    # ------------------------------------------------------------------
    if compose_file is None:
        compose_file = next((sdir / c for c in COMPOSE_CANDIDATES if (sdir / c).is_file()), None)
    if compose_file is None or not compose_file.is_file():
        return []
    sname = stack_name or sdir.name
    env = load_dotenv(sdir)

    # ------------------------------------------------------------------
    # Step 2: Parse YAML safely, surfacing broken files as explicit items
    # ------------------------------------------------------------------
    try:
        data = yaml.safe_load(compose_file.read_text(encoding='utf-8', errors='ignore')) or {}
    except Exception as e:
        # Fail-open: capture YAML syntax, encoding, or filesystem read errors
        # as a visible '(parse error)' row instead of aborting the entire scan.
        return [{
            'id': f'{sname}/(error)',
            'stack': sname,
            'service': '(parse error)',
            'container_name': '',
            'image': '',
            'compose_file': str(compose_file),
            'stack_dir': str(sdir),
            'compose_project': '',
            'standalone': False,
            'parse_error': str(e),
        }]

    # ------------------------------------------------------------------
    # Step 3: Normalize every image-backed service entry
    # ------------------------------------------------------------------
    proj_name = str(data.get('name') or '').strip()
    services = data.get('services') or {}
    items = []
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        raw_img = svc_cfg.get('image')
        if not raw_img:
            continue
        img = expand_vars(str(raw_img).strip(), env)
        cname = expand_vars(str(svc_cfg.get('container_name', '')).strip(), env)
        items.append({
            'id': f'{sname}/{svc_name}',
            'stack': sname,
            'service': svc_name,
            'container_name': cname,
            'image': img,
            'compose_file': str(compose_file),
            'stack_dir': str(sdir),
            'compose_project': proj_name or sdir.name,
            'standalone': False,
            'parse_error': None,
        })
    return items


def has_local_compose(root_dir: Path) -> bool:
    """
    Input:
      - Parameters:
          * root_dir (Path): Directory to inspect (typically current working dir).
      - External Sources:
          * Filesystem (read-only): Directory entries under root_dir and its
            direct non-hidden subdirectories.
          * Module constant COMPOSE_CANDIDATES.

    Objective:
      Quickly decide whether bare 'dockver' should scope locally to root_dir or
      automatically switch into host-wide Docker Engine auto-discovery.
      Returns True as soon as any Compose file is found in root_dir or a direct
      non-hidden child folder; fails open to False on OSError.

    Output:
      - Return (bool): True if a local Compose file exists; False otherwise.
      - Side Effects: Read-only directory listing and stat calls.

    Example Output:
      True   # root_dir contains compose.yaml or <child>/docker-compose.yml
      False  # empty or non-Docker directory like /tmp
    """
    try:
        for cand in COMPOSE_CANDIDATES:
            if (root_dir / cand).is_file():
                return True
        for entry in root_dir.iterdir():
            if entry.is_dir() and not entry.name.startswith('.'):
                for cand in COMPOSE_CANDIDATES:
                    if (entry / cand).is_file():
                        return True
    except OSError:
        pass
    return False


def discover_services(root_dir: Path) -> list:
    """
    Input:
      - Parameters:
          * root_dir (Path): Explicit single-stack directory or parent folder
            containing one or more stack subdirectories.
      - External Sources:
          * Filesystem (read-only): Compose files and .env files under root_dir
            or its immediate non-hidden subdirectories.
          * Module constant COMPOSE_CANDIDATES.

    Objective:
      Discover and parse all Docker Compose services scoped to root_dir.
      Processing rules:
        1. If root_dir itself contains a Compose file, scope solely to root_dir.
        2. Otherwise sort immediate non-hidden child directories case-insensitively
           and collect every directory containing a Compose file.
        3. Parse each discovered stack directory via _parse_compose_dir().

    Output:
      - Return (list[dict]): Ordered list of normalized service item dicts
        (empty list if no Compose files are found or root_dir is unreadable).
      - Side Effects: Read-only filesystem traversal and YAML/.env reads.

    Example Output:
      [{'id': 'caddy/caddy', 'stack': 'caddy', 'service': 'caddy', 'image': 'caddy:2-alpine', ...}]
    """
    stack_dirs = []
    for cand in COMPOSE_CANDIDATES:
        if (root_dir / cand).is_file():
            stack_dirs.append(root_dir)
            break

    if not stack_dirs:
        try:
            entries = sorted(root_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            entries = []
        for entry in entries:
            if entry.is_dir() and not entry.name.startswith('.'):
                for cand in COMPOSE_CANDIDATES:
                    if (entry / cand).is_file():
                        stack_dirs.append(entry)
                        break

    items = []
    for sdir in stack_dirs:
        items.extend(_parse_compose_dir(sdir))
    return items


def discover_host_services(containers: dict, include_siblings: bool = True):
    """
    Input:
      - Parameters:
          * containers (dict): Container index returned by
            get_running_containers() containing keys 'by_name', 'by_compose',
            and 'all'.
          * include_siblings (bool): If True, scan sibling subdirectories of
            each discovered stack parent root to also pick up 'docker compose
            down' stacks whose containers no longer exist (default True).
      - External Sources:
          * Filesystem (read-only): Compose files and sibling directories
            referenced by com.docker.compose.project.config_files and
            com.docker.compose.project.working_dir labels.
          * Module constant COMPOSE_CANDIDATES.

    Objective:
      Perform zero-config host-wide discovery of every Compose stack and
      standalone 'docker run' container on the machine.
      Processing rules:
        1. Extract existing Compose file paths and working directories from
           Docker Engine container labels and record their parent stack roots.
        2. Optionally walk sibling directories under each discovered parent
           root to catch stopped/removed stacks that still live on disk.
        3. Disambiguate colliding folder names ('<parent>/<name>') and parse
           every discovered stack via _parse_compose_dir().
        4. Match live/stopped containers to parsed Compose services and append
           every unmatched container under the '(standalone)' virtual stack
           with standalone=True.

    Output:
      - Return (tuple[list[dict], list[Path]]):
          * items: Ordered list of Compose and '(standalone)' service dicts.
          * discovered_roots: Deduplicated list of resolved parent directories
            hosting discovered Compose stacks.
      - Side Effects: Read-only filesystem stat, iterdir, and YAML/.env reads.

    Example Output:
      (
          [{'id': 'jellyfin/jellyfin', ...}, {'id': '(standalone)/ad-hoc-redis', 'standalone': True, ...}],
          [Path('/home/hu5h/docker')],
      )
    """
    # ------------------------------------------------------------------
    # Step 1: Collect Compose stack paths from Docker container labels
    # ------------------------------------------------------------------
    stack_map = OrderedDict()  # resolved stack_dir -> compose_file Path (or None to auto-pick)
    parent_roots = OrderedDict()  # resolved parent_dir -> True

    for cinfo in containers.get('all', []):
        raw_cfgs = (cinfo.get('compose_config_files') or '').strip()
        raw_wdir = (cinfo.get('compose_working_dir') or '').strip()

        chosen_cf = None
        if raw_cfgs:
            for part in raw_cfgs.split(','):
                p = Path(part.strip())
                if p.is_file():
                    chosen_cf = p.resolve()
                    break

        sdir = None
        if raw_wdir:
            wp = Path(raw_wdir)
            if wp.is_dir():
                sdir = wp.resolve()
        if sdir is None and chosen_cf is not None:
            sdir = chosen_cf.parent

        if sdir is not None:
            if chosen_cf is None:
                chosen_cf = next(((sdir / c).resolve() for c in COMPOSE_CANDIDATES if (sdir / c).is_file()), None)
            if chosen_cf is not None:
                if sdir not in stack_map:
                    stack_map[sdir] = chosen_cf
                parent = sdir.parent
                if parent != sdir and parent != parent.parent:
                    parent_roots[parent] = True

    # ------------------------------------------------------------------
    # Step 2: Scan sibling directories of stack roots to catch down stacks
    # ------------------------------------------------------------------
    if include_siblings:
        for parent in list(parent_roots.keys()):
            try:
                children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in children:
                if not entry.is_dir() or entry.name.startswith('.'):
                    continue
                rdir = entry.resolve()
                if rdir in stack_map:
                    continue
                cf = next(((rdir / c).resolve() for c in COMPOSE_CANDIDATES if (rdir / c).is_file()), None)
                if cf is not None:
                    stack_map[rdir] = cf

    # ------------------------------------------------------------------
    # Step 3: Disambiguate stack names and parse every discovered Compose dir
    # ------------------------------------------------------------------
    name_counts = {}
    for sdir in stack_map:
        name_counts[sdir.name] = name_counts.get(sdir.name, 0) + 1

    items = []
    for sdir in sorted(stack_map.keys(), key=lambda p: (p.name.lower(), str(p))):
        sname = f'{sdir.parent.name}/{sdir.name}' if name_counts.get(sdir.name, 0) > 1 else sdir.name
        items.extend(_parse_compose_dir(sdir, compose_file=stack_map[sdir], stack_name=sname))

    # ------------------------------------------------------------------
    # Step 4: Match containers to Compose services and append standalones
    # ------------------------------------------------------------------
    matched_cids = set()
    by_name = containers.get('by_name', {})
    by_compose = containers.get('by_compose', {})
    by_wdir_svc = {
        (c.get('compose_working_dir', ''), c.get('compose_service', '')): c
        for c in containers.get('all', [])
        if c.get('compose_working_dir') and c.get('compose_service')
    }
    for it in items:
        c = None
        if it['container_name'] and it['container_name'] in by_name:
            c = by_name[it['container_name']]
        elif (it.get('stack_dir', ''), it['service']) in by_wdir_svc:
            c = by_wdir_svc[(it.get('stack_dir', ''), it['service'])]
        elif (it.get('compose_project') or it['stack'], it['service']) in by_compose:
            c = by_compose[(it.get('compose_project') or it['stack'], it['service'])]
        elif (it['stack'], it['service']) in by_compose:
            c = by_compose[(it['stack'], it['service'])]
        elif it['service'] in by_name:
            c = by_name[it['service']]
        if c and c.get('id'):
            matched_cids.add(c['id'])

    for cinfo in sorted(containers.get('all', []), key=lambda c: c.get('name', '').lower()):
        if cinfo.get('id') in matched_cids:
            continue
        img = (cinfo.get('config_image') or '').strip()
        cname = (cinfo.get('name') or cinfo.get('id') or '').strip()
        if not img or not cname:
            continue
        items.append({
            'id': f'(standalone)/{cname}',
            'stack': '(standalone)',
            'service': cname,
            'container_name': cname,
            'image': img,
            'compose_file': '',
            'stack_dir': '',
            'compose_project': '',
            'standalone': True,
            'parse_error': None,
        })

    return items, list(parent_roots.keys())


################################################################################
# Local Docker & Upstream Registry Telemetry
################################################################################

def host_platform_key() -> str:
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Python stdlib OS architecture probe: platform.machine().

    Objective:
      Translate the host CPU architecture reported by platform.machine() into
      the OCI platform string ('linux/<arch>') used to pick matching manifest
      entries in Docker Hub and OCI image indexes.

    Output:
      - Return (str): OCI platform key (e.g. 'linux/amd64', 'linux/arm64',
        'linux/arm/v7', or 'linux/<raw_machine>' fallback).
      - Side Effects: None (pure syscall read).

    Example Output:
      'linux/amd64'
      'linux/arm64'
    """
    m = platform.machine().lower()
    arch_map = {
        'x86_64': 'amd64',
        'amd64': 'amd64',
        'aarch64': 'arm64',
        'arm64': 'arm64',
        'armv7l': 'arm/v7',
    }
    return f"linux/{arch_map.get(m, m)}"


def extract_version_label(labels: dict) -> str:
    """
    Input:
      - Parameters:
          * labels (dict): Image OCI/legacy label map (non-dict values return '').
      - External Sources: None.

    Objective:
      Extract a human-readable application version string from standard image
      metadata labels in priority order: org.opencontainers.image.version,
      io.hass.version, org.label-schema.version, build_version, version.
      Strips LinuxServer.io 'Linuxserver.io version:- <ver> Build-date:- ...'
      wrappers when present.

    Output:
      - Return (str): Extracted version token, or '' when no version label is
        present.
      - Side Effects: None (pure function).

    Example Output:
      '2.11.7'
      '10.10.3-ls42'
      ''
    """
    if not isinstance(labels, dict):
        return ''
    for key in (
        'org.opencontainers.image.version',
        'io.hass.version',
        'org.label-schema.version',
        'build_version',
        'version',
    ):
        val = labels.get(key)
        if val:
            val = str(val).strip()
            m = re.search(r'version:-\s*(\S+)', val)
            if m:
                val = m.group(1)
            return val
    return ''


def fmt_iso_date(iso_str: str) -> str:
    """
    Input:
      - Parameters:
          * iso_str (str): ISO-8601 timestamp string (e.g. from Docker or
            Docker Hub metadata) or empty string.
      - External Sources: None.

    Objective:
      Normalize an ISO-8601 timestamp into a compact 'YYYY-MM-DD' date token
      for overview and detail cards; return '' on empty or malformed input.

    Output:
      - Return (str): 'YYYY-MM-DD' string or '' if no leading date matches.
      - Side Effects: None (pure function).

    Example Output:
      '2026-11-30'
      ''
    """
    if not iso_str:
        return ''
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(iso_str))
    if not m:
        return ''
    return f'{m.group(1)}-{m.group(2)}-{m.group(3)}'


def fmt_size(num_bytes: int) -> str:
    """
    Input:
      - Parameters:
          * num_bytes (int): Non-negative byte count (0 or None yields '-').
      - External Sources: None.

    Objective:
      Format a byte size into a compact human-readable binary unit string
      (B, KB, MB rounded to whole numbers; GB, TB, PB formatted to 1 decimal
      place) for image size badges.

    Output:
      - Return (str): Formatted size string, or '-' when num_bytes <= 0.
      - Side Effects: None (pure function).

    Example Output:
      '1.9 GB'
      '470 MB'
      '-'
    """
    if not num_bytes or num_bytes <= 0:
        return '-'
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if num_bytes < 1024.0:
            return f'{num_bytes:.1f} {unit}' if unit in ('GB', 'TB') else f'{int(round(num_bytes))} {unit}'
        num_bytes /= 1024.0
    return f'{num_bytes:.1f} PB'


def short_sha(digest: str, length: int = 10) -> str:
    """
    Input:
      - Parameters:
          * digest (str): Full image ref with '@sha256:...', 'sha256:...' hash,
            raw hex digest, or empty string.
          * length (int): Number of leading hex characters to return (default 10).
      - External Sources: None.

    Objective:
      Strip any repository '@' prefix and 'sha256:' algorithm prefix from a
      content digest and truncate to length hex characters for compact display.

    Output:
      - Return (str): Truncated hex digest prefix, or '' if digest is empty.
      - Side Effects: None (pure function).

    Example Output:
      'deadbeef12'  # short_sha('repo@sha256:deadbeef123456', 10)
      ''            # short_sha('')
    """
    if not digest:
        return ''
    if '@' in digest:
        digest = digest.split('@', 1)[1]
    if digest.startswith('sha256:'):
        digest = digest[7:]
    return digest[:length]


def get_running_containers() -> dict:
    """
    Input:
      - Parameters: None.
      - External Sources:
          * Subprocess: ['docker', 'ps', '-a', '--format', '{{.ID}}'] (15s timeout).
          * Subprocess: ['docker', 'inspect', <id>, ...] (20s timeout).

    Objective:
      Snapshot every Docker container on the host (running and stopped) and
      index them by container name and Compose (project, service) pair so
      service checks and host-wide discovery can correlate Compose declarations
      with live container state.
      Processing rules:
        1. List all container IDs via 'docker ps -a'; return empty indexes when
           none exist.
        2. Inspect all containers in a single batched 'docker inspect' call;
           return empty indexes on non-zero returncode.
        3. Normalize each container record including running state, health,
           image ID, config image, and Docker Compose labels.

    Output:
      - Return (dict): Container index with keys:
          * by_name (dict[str, dict]): Container name -> normalized info dict.
          * by_compose (dict[tuple[str, str], dict]): (project, service) -> info.
          * all (list[dict]): All normalized container info dicts.
      - Side Effects: Spawns read-only 'docker ps' and 'docker inspect'
        subprocesses (shell=False).

    Example Output:
      {
          'by_name': {'caddy': {'id': 'a1b2c3d4e5f6', 'name': 'caddy', 'running': True, ...}},
          'by_compose': {('caddy', 'caddy'): {'id': 'a1b2c3d4e5f6', ...}},
          'all': [{'id': 'a1b2c3d4e5f6', 'name': 'caddy', 'running': True, 'status': 'running', ...}],
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Enumerate all container IDs and batch-inspect metadata
    # ------------------------------------------------------------------
    r = subprocess.run(['docker', 'ps', '-a', '--format', '{{.ID}}'], capture_output=True, text=True, timeout=15)
    ids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if not ids:
        return {'by_name': {}, 'by_compose': {}, 'all': []}

    r2 = subprocess.run(['docker', 'inspect'] + ids, capture_output=True, text=True, timeout=20)
    if r2.returncode != 0:
        return {'by_name': {}, 'by_compose': {}, 'all': []}

    # ------------------------------------------------------------------
    # Step 2: Normalize container records and build lookup indexes
    # ------------------------------------------------------------------
    by_name = {}
    by_compose = {}
    all_ctrs = []
    for c in json.loads(r2.stdout):
        name = c.get('Name', '').lstrip('/')
        state = c.get('State', {})
        health = (state.get('Health') or {}).get('Status', '')
        labels = (c.get('Config') or {}).get('Labels') or {}
        proj = labels.get('com.docker.compose.project', '')
        svc = labels.get('com.docker.compose.service', '')
        info = {
            'id': c.get('Id', '')[:12],
            'name': name,
            'running': bool(state.get('Running')),
            'status': state.get('Status', 'unknown'),
            'health': health,
            'started_at': fmt_iso_date(state.get('StartedAt', '')),
            'image_id': c.get('Image', ''),
            'config_image': (c.get('Config') or {}).get('Image', ''),
            'compose_project': proj,
            'compose_service': svc,
            'compose_working_dir': labels.get('com.docker.compose.project.working_dir', ''),
            'compose_config_files': labels.get('com.docker.compose.project.config_files', ''),
        }
        all_ctrs.append(info)
        if name:
            by_name[name] = info
        if proj and svc:
            by_compose[(proj, svc)] = info
    return {'by_name': by_name, 'by_compose': by_compose, 'all': all_ctrs}


def inspect_local_image(image_ref: str) -> dict:
    """
    Input:
      - Parameters:
          * image_ref (str): Docker image reference (e.g. 'caddy:2-alpine' or
            'ghcr.io/org/app:latest').
      - External Sources:
          * Subprocess: ['docker', 'image', 'inspect', image_ref] (10s timeout).

    Objective:
      Inspect whether image_ref exists in the local Docker image store and
      extract its image ID, repo digests, creation date, uncompressed size,
      OCI version label, and full label dictionary. Returns a present=False
      skeleton when the image has not been pulled locally.

    Output:
      - Return (dict): Always contains keys:
          * present (bool), id (str), digests (list[str]), created (str),
            size (int), version (str), labels (dict[str, str]).
      - Side Effects: Spawns read-only 'docker image inspect' subprocess
        (shell=False).

    Example Output:
      {
          'present': True,
          'id': 'sha256:aaaa...',
          'digests': ['sha256:bbbb...'],
          'created': '2026-11-20',
          'size': 48234496,
          'version': '2.11.7',
          'labels': {'org.opencontainers.image.version': '2.11.7'},
      }
    """
    r = subprocess.run(['docker', 'image', 'inspect', image_ref], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        return {'present': False, 'digests': [], 'labels': {}, 'size': 0, 'created': '', 'version': '', 'id': ''}
    arr = json.loads(r.stdout)
    if not arr:
        return {'present': False, 'digests': [], 'labels': {}, 'size': 0, 'created': '', 'version': '', 'id': ''}
    img = arr[0]
    digests = []
    for rd in img.get('RepoDigests') or []:
        if '@' in rd:
            digests.append(rd.split('@', 1)[1])
    labels = (img.get('Config') or {}).get('Labels') or {}
    return {
        'present': True,
        'id': img.get('Id', ''),
        'digests': digests,
        'created': fmt_iso_date(img.get('Created', '')),
        'size': img.get('Size', 0),
        'version': extract_version_label(labels),
        'labels': labels,
    }


def parse_dockerhub_ref(image_ref: str):
    """
    Input:
      - Parameters:
          * image_ref (str): Docker image reference with optional registry
            host, namespace, tag, or '@sha256:...' digest suffix.
      - External Sources: None.

    Objective:
      Determine whether image_ref targets Docker Hub (implicit official
      library, implicit <user>/<repo>, or explicit docker.io / index.docker.io
      / registry-1.docker.io host) and split it into (namespace, repo, tag) for
      zero-pull-quota Hub web API queries. Returns None for third-party
      registries (ghcr.io, lscr.io, quay.io, localhost:5000, etc.).

    Output:
      - Return (tuple[str, str, str] | None): (namespace, repository, tag)
        tuple for Docker Hub refs (defaulting namespace to 'library' and tag to
        'latest'), or None for non-Docker-Hub refs.
      - Side Effects: None (pure function).

    Example Output:
      ('library', 'nginx', '1.27-alpine')
      ('louislam', 'uptime-kuma', '1')
      None  # for 'ghcr.io/immich-app/immich-server:release'
    """
    ref = image_ref.split('@', 1)[0]
    parts = ref.split('/')
    if len(parts) == 1:
        ns = 'library'
        repo_tag = parts[0]
    elif len(parts) == 2:
        if '.' in parts[0] or ':' in parts[0] or parts[0] == 'localhost':
            if parts[0] in ('docker.io', 'index.docker.io', 'registry-1.docker.io'):
                ns = 'library'
                repo_tag = parts[1]
            else:
                return None
        else:
            ns = parts[0]
            repo_tag = parts[1]
    else:
        if parts[0] in ('docker.io', 'index.docker.io', 'registry-1.docker.io'):
            ns = parts[1]
            repo_tag = '/'.join(parts[2:])
        else:
            return None

    if ':' in repo_tag:
        repo, tag = repo_tag.rsplit(':', 1)
    else:
        repo, tag = repo_tag, 'latest'
    return ns, repo, tag


def inspect_dockerhub_web_api(ns: str, repo: str, tag: str, plat: str) -> dict:
    """
    Input:
      - Parameters:
          * ns (str): Docker Hub namespace (e.g. 'library' or 'louislam').
          * repo (str): Repository name (e.g. 'nginx').
          * tag (str): Tag name (e.g. 'latest' or '1.27-alpine').
          * plat (str): Target OCI platform string (e.g. 'linux/amd64').
      - External Sources:
          * HTTPS endpoint: https://hub.docker.com/v2/repositories/{ns}/{repo}/tags/{tag}
            (GET, 15s timeout, User-Agent 'dockver/<VERSION>').
          * Module constant VERSION.

    Objective:
      Fetch upstream tag digests, push date, and compressed platform image size
      from the public Docker Hub web metadata API without touching
      registry-1.docker.io, consuming 0 Docker Hub pull-rate-limit quota.
      Processing rules:
        1. Issue HTTPS GET with 15s timeout; on HTTP or network/JSON error,
           return a structured ok=False error dict (fail-open so callers can
           fall back to registry v2 manifest inspection).
        2. Collect both the top-level manifest-list digest and the platform-
           specific image digest, push timestamp, and compressed byte size.

    Output:
      - Return (dict): Structured upstream metadata dict:
          * Success: ok=True, source='hub_api', digests (set[str]),
            top_digest (str), plat_digest (str), compressed_size (int),
            created (str), version (''), labels ({}).
          * Failure: ok=False, error (str), digests (empty set), labels ({}).
      - Side Effects: Performs one read-only HTTPS GET request to hub.docker.com.

    Example Output:
      {
          'ok': True,
          'source': 'hub_api',
          'digests': {'sha256:aaaa...', 'sha256:bbbb...'},
          'top_digest': 'sha256:aaaa...',
          'plat_digest': 'sha256:bbbb...',
          'compressed_size': 492600000,
          'created': '2026-11-30',
          'version': '',
          'labels': {},
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Query Docker Hub public tag metadata endpoint over HTTPS
    # ------------------------------------------------------------------
    url = f'https://hub.docker.com/v2/repositories/{ns}/{repo}/tags/{tag}'
    req = urllib.request.Request(url, headers={'User-Agent': f'dockver/{VERSION}'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='ignore'))
    except urllib.error.HTTPError as e:
        return {'ok': False, 'error': f'hub HTTP {e.code}', 'digests': set(), 'labels': {}}
    except Exception as e:
        # Fail-open: return structured error on DNS, TLS, timeout, or JSON
        # failure so inspect_upstream_image() can attempt registry fallback.
        return {'ok': False, 'error': f'hub err: {str(e)[:24]}', 'digests': set(), 'labels': {}}

    # ------------------------------------------------------------------
    # Step 2: Extract manifest-list and host-platform digests + size/date
    # ------------------------------------------------------------------
    digests = set()
    top_digest = data.get('digest') or ''
    if top_digest:
        digests.add(top_digest)

    plat_os, plat_arch = (plat.split('/', 1) + [''])[:2]
    plat_digest = ''
    plat_pushed = ''
    plat_size = 0
    for im in data.get('images') or []:
        if im.get('os') == plat_os and im.get('architecture') == plat_arch:
            d = im.get('digest') or ''
            if d:
                digests.add(d)
                if not plat_digest:
                    plat_digest = d
                    plat_pushed = im.get('last_pushed') or ''
                    plat_size = int(im.get('size') or 0)

    pushed = fmt_iso_date(plat_pushed or data.get('tag_last_pushed') or data.get('last_updated') or '')
    return {
        'ok': True,
        'source': 'hub_api',
        'digests': digests,
        'top_digest': top_digest or plat_digest,
        'plat_digest': plat_digest,
        'compressed_size': plat_size,
        'created': pushed,
        'version': '',
        'labels': {},
    }


def inspect_upstream_manifest(image_ref: str, plat: str) -> dict:
    """
    Input:
      - Parameters:
          * image_ref (str): Upstream Docker/OCI image reference.
          * plat (str): Target OCI platform string (e.g. 'linux/amd64').
      - External Sources:
          * Subprocess: ['docker', 'buildx', 'imagetools', 'inspect',
            '--format', '{{json .Manifest}}', image_ref] (25s timeout; queries
            remote OCI registry via Docker CLI credentials).

    Objective:
      Inspect an upstream OCI manifest or manifest list without pulling image
      layers, used for non-Docker-Hub registries (ghcr.io, lscr.io, quay.io,
      private registries) and as a fallback when Docker Hub web API fails.
      Processing rules:
        1. Run 'docker buildx imagetools inspect' with a 25s timeout and map
           timeouts or HTTP 429 rate limits into concise error strings.
        2. Parse JSON manifest output and collect both the top-level digest and
           the host-platform child manifest digest.

    Output:
      - Return (dict): Structured upstream manifest dict:
          * Success: ok=True, source='registry_v2', digests (set[str]),
            top_digest (str), plat_digest (str), created (''), version (''),
            labels ({}).
          * Failure: ok=False, error (str), digests (empty set), labels ({}).
      - Side Effects: Spawns read-only 'docker buildx imagetools inspect'
        subprocess (shell=False) making network requests to the target registry.

    Example Output:
      {
          'ok': True,
          'source': 'registry_v2',
          'digests': {'sha256:1111...', 'sha256:2222...'},
          'top_digest': 'sha256:1111...',
          'plat_digest': 'sha256:2222...',
          'created': '',
          'version': '',
          'labels': {},
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Query remote registry manifest via docker buildx imagetools
    # ------------------------------------------------------------------
    try:
        r = subprocess.run(
            ['docker', 'buildx', 'imagetools', 'inspect', '--format', '{{json .Manifest}}', image_ref],
            capture_output=True, text=True, timeout=25
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'registry timeout', 'digests': set(), 'labels': {}}

    if r.returncode != 0:
        err = (r.stderr or r.stdout or 'inspect failed').strip().splitlines()
        msg = err[-1] if err else 'inspect failed'
        if '429' in msg or 'toomanyrequests' in msg.lower():
            msg = 'rate limited (429)'
        return {'ok': False, 'error': msg, 'digests': set(), 'labels': {}}

    # ------------------------------------------------------------------
    # Step 2: Parse manifest JSON and extract top + host-platform digests
    # ------------------------------------------------------------------
    try:
        manifest = json.loads(r.stdout.strip()) if r.stdout.strip() else {}
    except json.JSONDecodeError:
        manifest = {}

    digests = set()
    top_digest = manifest.get('digest', '')
    if top_digest:
        digests.add(top_digest)

    plat_os, plat_arch = (plat.split('/', 1) + [''])[:2]
    plat_digest = ''
    for m in manifest.get('manifests') or []:
        p = m.get('platform') or {}
        if p.get('os') == plat_os and p.get('architecture') == plat_arch:
            d = m.get('digest', '')
            if d:
                digests.add(d)
                if not plat_digest:
                    plat_digest = d

    return {
        'ok': True,
        'source': 'registry_v2',
        'digests': digests,
        'top_digest': top_digest or plat_digest,
        'plat_digest': plat_digest,
        'created': '',
        'version': '',
        'labels': {},
    }


def enrich_upstream_config(image_ref: str, plat: str, upstream: dict) -> dict:
    """
    Input:
      - Parameters:
          * image_ref (str): Non-Docker-Hub upstream image reference.
          * plat (str): Target OCI platform string (e.g. 'linux/amd64').
          * upstream (dict): Existing ok=True upstream dict from
            inspect_upstream_manifest() to enrich in place.
      - External Sources:
          * Subprocess: ['docker', 'buildx', 'imagetools', 'inspect',
            '--format', '{{json .Image}}', image_ref] (15s timeout).

    Objective:
      Best-effort fetch of upstream OCI image config (created date, version
      label, and full labels map) for non-Docker-Hub images whose digest
      differs from the local image. Fails open on timeout, non-zero exit, or
      malformed JSON by returning upstream unchanged.

    Output:
      - Return (dict): The enriched (or unchanged on fallback) upstream dict.
      - Side Effects: Mutates upstream dict in place ('created', 'version',
        'labels') and spawns a read-only 'docker buildx imagetools inspect'
        subprocess (shell=False).

    Example Output:
      {'ok': True, 'source': 'registry_v2', 'created': '2026-11-30', 'version': 'v1.120.0', 'labels': {...}, ...}
    """
    try:
        r = subprocess.run(
            ['docker', 'buildx', 'imagetools', 'inspect', '--format', '{{json .Image}}', image_ref],
            capture_output=True, text=True, timeout=15
        )
    except subprocess.TimeoutExpired:
        return upstream
    if r.returncode != 0 or not r.stdout.strip():
        return upstream
    try:
        images_obj = json.loads(r.stdout.strip())
    except json.JSONDecodeError:
        return upstream

    img_cfg = {}
    if isinstance(images_obj, dict):
        if plat in images_obj and isinstance(images_obj[plat], dict):
            img_cfg = images_obj[plat]
        elif 'config' in images_obj:
            img_cfg = images_obj
        else:
            for v in images_obj.values():
                if isinstance(v, dict) and 'config' in v:
                    img_cfg = v
                    break

    labels = (img_cfg.get('config') or {}).get('Labels') or {}
    created = fmt_iso_date(img_cfg.get('created', ''))
    if created:
        upstream['created'] = created
    ver = extract_version_label(labels)
    if ver:
        upstream['version'] = ver
    if labels:
        upstream['labels'] = labels
    return upstream


def inspect_upstream_image(image_ref: str, plat: str, local: dict = None) -> dict:
    """
    Input:
      - Parameters:
          * image_ref (str): Image reference to inspect upstream.
          * plat (str): Target OCI platform string (e.g. 'linux/amd64').
          * local (dict | None): Local image inspection dict from
            inspect_local_image() used to reuse local OCI metadata when digests
            already match.
      - External Sources:
          * Remote HTTPS API (hub.docker.com) via inspect_dockerhub_web_api()
            or remote OCI registry via inspect_upstream_manifest() and
            enrich_upstream_config().

    Objective:
      Coordinate upstream version/digest resolution with zero Docker Hub pull
      quota usage.
      Processing rules:
        1. Route Docker Hub refs to inspect_dockerhub_web_api() first, falling
           back to inspect_upstream_manifest() only if Hub web API fails.
        2. Route non-Docker-Hub refs directly to inspect_upstream_manifest().
        3. If local image digests intersect upstream digests, copy local
           created/version/labels immediately (avoiding extra network calls).
        4. Never call enrich_upstream_config() on hub_api results so
           registry-1.docker.io pull quota remains completely untouched; enrich
           outdated non-Hub images via enrich_upstream_config().

    Output:
      - Return (dict): Upstream telemetry dict (ok, source, digests,
        top_digest, plat_digest, created, version, labels, and optional
        compressed_size or error).
      - Side Effects: Performs HTTPS and/or read-only docker buildx registry
        requests.

    Example Output:
      {'ok': True, 'source': 'hub_api', 'digests': {'sha256:...'}, 'top_digest': 'sha256:...', 'created': '2026-11-30', 'version': '2.11.7', 'labels': {...}}
    """
    hub = parse_dockerhub_ref(image_ref)
    if hub is not None:
        up = inspect_dockerhub_web_api(hub[0], hub[1], hub[2], plat)
        if not up['ok']:
            up = inspect_upstream_manifest(image_ref, plat)
    else:
        up = inspect_upstream_manifest(image_ref, plat)

    if not up['ok']:
        return up

    local_digests = set((local or {}).get('digests') or [])
    if local and local.get('present') and (local_digests & up['digests']):
        up['created'] = local.get('created', '') or up.get('created', '')
        up['version'] = local.get('version', '')
        up['labels'] = local.get('labels', {})
        return up

    # Never hit registry-1.docker.io during scans so Docker Hub pull quota stays 100% untouched!
    if up.get('source') == 'hub_api':
        return up

    return enrich_upstream_config(image_ref, plat, up)


def format_compact_ver(ver: str, digest: str, dt: str) -> str:
    """
    Input:
      - Parameters:
          * ver (str): OCI version label string (may be '').
          * digest (str): Full or prefixed sha256 digest (may be '').
          * dt (str): 'YYYY-MM-DD' build/push date string (may be '').
      - External Sources: None.

    Objective:
      Produce the concise LOCAL/UPSTREAM table cell label: prefer explicit OCI
      version label when available; otherwise show 10-char digest plus YY-MM-DD
      date, or whichever non-empty identifier exists, falling back to '-'.

    Output:
      - Return (str): Compact version display string.
      - Side Effects: None (pure function).

    Example Output:
      '2.11.7'
      'deadbeef12 (26-11-30)'
      '-'
    """
    if ver:
        return ver
    s = short_sha(digest, 10)
    if s and dt:
        return f'{s} ({dt[2:]})'
    return s or dt or '-'


def check_item(item: dict, containers: dict, plat: str, upstream_cache: dict = None) -> dict:
    """
    Input:
      - Parameters:
          * item (dict): Normalized service descriptor from _parse_compose_dir()
            or discover_host_services().
          * containers (dict): Container index from get_running_containers().
          * plat (str): Target OCI platform key (e.g. 'linux/amd64').
          * upstream_cache (dict[str, dict] | None): Optional pre-fetched
            image_ref -> upstream telemetry cache to avoid redundant queries.
      - External Sources:
          * System clock: datetime.now() for checked_at timestamp.
          * Local Docker store via inspect_local_image().
          * Upstream registry via inspect_upstream_image() when image is
            unpinned and absent from upstream_cache.

    Objective:
      Combine Compose/standalone declaration, live container state, local
      Docker image inspection, and upstream registry metadata into a complete
      service telemetry record with an authoritative status verdict.
      Processing rules:
        1. Short-circuit YAML parse errors into status_code='error' ('PARSE ERR').
        2. Match the live container (by explicit container_name, Compose
           (project, service), (stack, service), or service name) and derive
           state_code ('up', 'down', or 'none').
        3. Inspect local image; if image_ref is '@sha256:' pinned, classify as
           'not_pulled', 'restart' (running container image ID differs from
           local image ID), or 'pinned' without contacting any registry.
        4. For unpinned images, resolve upstream from cache or live query and
           classify into 'error', 'not_pulled', 'update' (no digest overlap),
           'restart' (running container lags pulled image), or 'current'.

    Output:
      - Return (dict): Shallow copy of item enriched with keys: checked_at,
        container, state_code, state_text, local, local_short, upstream,
        upstream_short, status_code, status_text.
      - Side Effects: Runs read-only inspect_local_image() and, on cache miss,
        inspect_upstream_image().

    Example Output:
      {
          'id': 'caddy/caddy',
          'stack': 'caddy',
          'service': 'caddy',
          'image': 'caddy:2-alpine',
          'checked_at': '14:22:05',
          'state_code': 'up',
          'state_text': 'UP',
          'status_code': 'current',
          'status_text': 'CURRENT',
          'local_short': '2.11.7',
          'upstream_short': '2.11.7',
          'local': {'present': True, ...},
          'upstream': {'ok': True, ...},
          'container': {'id': 'a1b2c3d4e5f6', 'running': True, ...},
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Stamp check time and short-circuit Compose YAML parse errors
    # ------------------------------------------------------------------
    res = dict(item)
    res['checked_at'] = datetime.now().strftime('%H:%M:%S')
    if item.get('parse_error'):
        res.update({
            'status_code': 'error',
            'status_text': 'PARSE ERR',
            'state_code': 'none',
            'state_text': 'NONE',
            'local_short': '-',
            'upstream_short': item['parse_error'],
            'local': {'present': False, 'digests': [], 'labels': {}},
            'upstream': {'ok': False, 'error': item['parse_error'], 'labels': {}},
            'container': None,
        })
        return res

    # ------------------------------------------------------------------
    # Step 2: Match container runtime state and inspect local image store
    # ------------------------------------------------------------------
    img_ref = item['image']
    is_pinned = '@sha256:' in img_ref

    cinfo = None
    if item['container_name'] and item['container_name'] in containers['by_name']:
        cinfo = containers['by_name'][item['container_name']]
    elif (item.get('compose_project') or item['stack'], item['service']) in containers['by_compose']:
        cinfo = containers['by_compose'][(item.get('compose_project') or item['stack'], item['service'])]
    elif (item['stack'], item['service']) in containers['by_compose']:
        cinfo = containers['by_compose'][(item['stack'], item['service'])]
    elif item['service'] in containers['by_name']:
        cinfo = containers['by_name'][item['service']]

    res['container'] = cinfo
    if cinfo:
        res['state_code'] = 'up' if cinfo['running'] else 'down'
        res['state_text'] = 'UP' if cinfo['running'] else cinfo['status'].upper()
    else:
        res['state_code'] = 'none'
        res['state_text'] = 'NO CTR'

    local = inspect_local_image(img_ref)
    res['local'] = local
    if local['present']:
        ldig = local['digests'][0] if local['digests'] else local['id']
        res['local_short'] = format_compact_ver(local['version'], ldig, local['created'])
    else:
        res['local_short'] = 'not pulled'

    # ------------------------------------------------------------------
    # Step 3: Handle @sha256-pinned images without remote registry queries
    # ------------------------------------------------------------------
    if is_pinned:
        pin_sha = short_sha(img_ref, 10)
        res['upstream'] = {
            'ok': True, 'pinned': True, 'top_digest': img_ref.split('@', 1)[1],
            'created': local.get('created', ''), 'version': local.get('version', ''), 'labels': local.get('labels', {}),
        }
        res['upstream_short'] = f'pinned @{pin_sha}'
        if not local['present']:
            res['status_code'] = 'not_pulled'
            res['status_text'] = 'MISSING'
        elif cinfo and cinfo['running'] and cinfo['image_id'] != local['id']:
            res['status_code'] = 'restart'
            res['status_text'] = 'RESTART'
        else:
            res['status_code'] = 'pinned'
            res['status_text'] = 'PINNED'
        return res

    # ------------------------------------------------------------------
    # Step 4: Compare local digests vs. upstream digests for final status
    # ------------------------------------------------------------------
    if upstream_cache is not None and img_ref in upstream_cache:
        upstream = upstream_cache[img_ref]
    else:
        upstream = inspect_upstream_image(img_ref, plat, local=local)
    res['upstream'] = upstream

    if not upstream['ok']:
        res['upstream_short'] = upstream['error']
        res['status_code'] = 'error'
        res['status_text'] = 'ERROR'
        return res

    res['upstream_short'] = format_compact_ver(upstream['version'], upstream['top_digest'], upstream['created'])

    if not local['present']:
        res['status_code'] = 'not_pulled'
        res['status_text'] = 'MISSING'
    else:
        up_to_date = bool(set(local['digests']) & upstream['digests'])
        if not up_to_date:
            res['status_code'] = 'update'
            res['status_text'] = 'UPDATE'
        elif cinfo and cinfo['running'] and cinfo['image_id'] != local['id']:
            res['status_code'] = 'restart'
            res['status_text'] = 'RESTART'
        else:
            res['status_code'] = 'current'
            res['status_text'] = 'CURRENT'
    return res


################################################################################
# Docker Storage & Stale Image/Volume/Cache Hygiene (via /var/run/docker.sock)
################################################################################

def _fmt_epoch_date(ts) -> str:
    """
    Input:
      - Parameters:
          * ts (int | float | str | None): Unix epoch timestamp in seconds
            (from Docker /system/df image Created field).
      - External Sources:
          * Local timezone conversion: datetime.fromtimestamp().

    Objective:
      Convert a positive Unix epoch timestamp into a 'YYYY-MM-DD' date string,
      failing open to '-' on non-positive, None, or out-of-range values.

    Output:
      - Return (str): Formatted 'YYYY-MM-DD' string or '-' on invalid input.
      - Side Effects: None (pure function aside from local timezone lookup).

    Example Output:
      '2026-11-30'
      '-'
    """
    try:
        v = int(ts)
        if v > 0:
            return datetime.fromtimestamp(v).strftime('%Y-%m-%d')
    except Exception:
        # Fail-open: malformed, None, or out-of-range epoch values display as
        # '-' rather than aborting Docker storage hygiene parsing.
        pass
    return '-'


def parse_docker_df(data: dict, volumes_skipped: bool = False) -> dict:
    """
    Input:
      - Parameters:
          * data (dict): Decoded JSON payload returned by Docker Engine
            GET /system/df (supports both modern ImageUsage/ContainerUsage/
            VolumeUsage/BuildCacheUsage envelopes and legacy Images/Containers/
            Volumes/BuildCache top-level arrays).
          * volumes_skipped (bool): True when volume disk calculation was
            bypassed due to /system/df timeout fallback (default False).
      - External Sources: None.

    Objective:
      Normalize Docker Engine storage telemetry into a single hygiene summary
      covering images (active, dangling, unused tagged), containers, local
      volumes, and build cache, along with exact reclaimable byte totals.
      Processing rules:
        1. Reject non-dict payloads with ok=False.
        2. Classify unattached images (Containers == 0) into dangling_images
           (no non-'<none>:<none>' tags) and unused_images, computing unique
           non-shared byte size and sorting largest first.
        3. Aggregate container writable layers, local volume sizes/links (top 6
           largest plus unattached volumes), and unused build cache entries.
        4. Prefer Docker Engine summary counters when present, falling back to
           accumulated item totals for legacy API responses.

    Output:
      - Return (dict): On error, {'ok': False, 'error': str}. On success, dict
        with keys: ok, error, volumes_skipped, images_total, images_active,
        images_size, images_reclaimable, dangling_images, unused_images,
        dangling_bytes, unused_bytes, volumes_total, volumes_active,
        volumes_unused, volumes_size, volumes_reclaimable, top_volumes,
        unused_volumes, build_cache_total, build_cache_size,
        build_cache_reclaimable, containers_total, containers_running,
        containers_stopped, containers_rw_size, containers_reclaimable,
        total_disk_bytes, total_reclaimable_bytes, safe_reclaimable_bytes.
      - Side Effects: None (pure function).

    Example Output:
      {
          'ok': True,
          'error': '',
          'volumes_skipped': False,
          'images_total': 3,
          'images_active': 1,
          'images_size': 10000000000,
          'images_reclaimable': 6000000000,
          'dangling_bytes': 2000000000,
          'unused_bytes': 4000000000,
          'total_disk_bytes': 69505000000,
          'total_reclaimable_bytes': 7302000000,
          'safe_reclaimable_bytes': 2300000000,
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Validate payload and classify dangling vs. unused images
    # ------------------------------------------------------------------
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'Invalid Docker /system/df response'}

    img_usage = data.get('ImageUsage') or {}
    raw_imgs = img_usage.get('Items') if isinstance(img_usage.get('Items'), list) else (data.get('Images') or [])

    dangling_images = []
    unused_images = []
    img_active = 0
    img_sum_size = 0
    dangling_bytes = 0
    unused_bytes = 0

    for im in raw_imgs:
        ctrs = int(im.get('Containers') or 0)
        sz = max(0, int(im.get('Size') or 0))
        sh = int(im.get('SharedSize') or 0)
        uniq = max(0, sz - max(0, sh)) if sh >= 0 else sz
        if ctrs > 0:
            img_active += 1
        img_sum_size += uniq

        tags = [t for t in (im.get('RepoTags') or []) if t and t != '<none>:<none>']
        raw_id = str(im.get('Id') or '')
        sid = short_sha(raw_id, 12)
        created = _fmt_epoch_date(im.get('Created'))

        if ctrs == 0:
            rec = {
                'id': raw_id,
                'short_id': sid,
                'tag': tags[0] if tags else '<none>:<none>',
                'tags': tags,
                'size': sz,
                'unique_size': uniq,
                'created': created,
                'dangling': (len(tags) == 0),
            }
            if not tags:
                dangling_images.append(rec)
                dangling_bytes += uniq
            else:
                unused_images.append(rec)
                unused_bytes += uniq

    dangling_images.sort(key=lambda x: x['unique_size'], reverse=True)
    unused_images.sort(key=lambda x: x['unique_size'], reverse=True)

    images_total = int(img_usage.get('TotalCount')) if img_usage.get('TotalCount') is not None else len(raw_imgs)
    images_active = int(img_usage.get('ActiveCount')) if img_usage.get('ActiveCount') is not None else img_active
    images_size = int(
        img_usage.get('TotalSize')
        if img_usage.get('TotalSize') is not None
        else (data.get('LayersSize') if data.get('LayersSize') is not None else img_sum_size)
    )
    images_reclaimable = (
        int(img_usage.get('Reclaimable'))
        if img_usage.get('Reclaimable') is not None
        else (dangling_bytes + unused_bytes)
    )

    # ------------------------------------------------------------------
    # Step 2: Aggregate container writable layers (running vs. stopped)
    # ------------------------------------------------------------------
    ctr_usage = data.get('ContainerUsage') or {}
    raw_ctrs = ctr_usage.get('Items') if isinstance(ctr_usage.get('Items'), list) else (data.get('Containers') or [])
    ctrs_running = 0
    ctrs_stopped = 0
    ctrs_rw_calc = 0
    ctrs_rec_calc = 0
    for c in raw_ctrs:
        st = str(c.get('State') or '').lower()
        rw = max(0, int(c.get('SizeRw') or 0))
        ctrs_rw_calc += rw
        if st == 'running':
            ctrs_running += 1
        else:
            ctrs_stopped += 1
            ctrs_rec_calc += rw

    containers_total = int(ctr_usage.get('TotalCount')) if ctr_usage.get('TotalCount') is not None else len(raw_ctrs)
    containers_rw_size = int(ctr_usage.get('TotalSize')) if ctr_usage.get('TotalSize') is not None else ctrs_rw_calc
    containers_reclaimable = int(ctr_usage.get('Reclaimable')) if ctr_usage.get('Reclaimable') is not None else ctrs_rec_calc

    # ------------------------------------------------------------------
    # Step 3: Aggregate local volumes and rank largest / unattached
    # ------------------------------------------------------------------
    vol_usage = data.get('VolumeUsage') or {}
    raw_vols = vol_usage.get('Items') if isinstance(vol_usage.get('Items'), list) else (data.get('Volumes') or [])
    vol_list = []
    unused_vols = []
    vol_active_calc = 0
    vol_size_calc = 0
    vol_rec_calc = 0
    for v in raw_vols:
        ud = v.get('UsageData') or {}
        vsz = max(0, int(ud.get('Size') or 0))
        refs = int(ud.get('RefCount') or 0)
        labels = v.get('Labels') or {}
        anon = 'com.docker.volume.anonymous' in labels
        vrec = {
            'name': str(v.get('Name') or ''),
            'size': vsz,
            'links': refs,
            'anonymous': anon,
        }
        vol_list.append(vrec)
        vol_size_calc += vsz
        if refs > 0:
            vol_active_calc += 1
        else:
            unused_vols.append(vrec)
            vol_rec_calc += vsz

    vol_list.sort(key=lambda x: x['size'], reverse=True)
    unused_vols.sort(key=lambda x: x['size'], reverse=True)

    volumes_total = int(vol_usage.get('TotalCount')) if vol_usage.get('TotalCount') is not None else len(raw_vols)
    volumes_active = int(vol_usage.get('ActiveCount')) if vol_usage.get('ActiveCount') is not None else vol_active_calc
    volumes_size = int(vol_usage.get('TotalSize')) if vol_usage.get('TotalSize') is not None else vol_size_calc
    volumes_reclaimable = int(vol_usage.get('Reclaimable')) if vol_usage.get('Reclaimable') is not None else vol_rec_calc

    # ------------------------------------------------------------------
    # Step 4: Aggregate build cache usage and compute combined totals
    # ------------------------------------------------------------------
    bc_usage = data.get('BuildCacheUsage') or {}
    raw_bc = bc_usage.get('Items') if isinstance(bc_usage.get('Items'), list) else (data.get('BuildCache') or [])
    bc_size_calc = 0
    bc_rec_calc = 0
    for b in raw_bc:
        bsz = max(0, int(b.get('Size') or 0))
        bc_size_calc += bsz
        if not b.get('InUse'):
            bc_rec_calc += bsz

    build_cache_total = int(bc_usage.get('TotalCount')) if bc_usage.get('TotalCount') is not None else len(raw_bc)
    build_cache_size = int(bc_usage.get('TotalSize')) if bc_usage.get('TotalSize') is not None else bc_size_calc
    build_cache_reclaimable = int(bc_usage.get('Reclaimable')) if bc_usage.get('Reclaimable') is not None else bc_rec_calc

    total_disk = images_size + volumes_size + build_cache_size + containers_rw_size
    total_reclaimable = images_reclaimable + volumes_reclaimable + build_cache_reclaimable + containers_reclaimable
    safe_reclaimable = dangling_bytes + build_cache_reclaimable

    return {
        'ok': True,
        'error': '',
        'volumes_skipped': volumes_skipped,
        'images_total': images_total,
        'images_active': images_active,
        'images_size': images_size,
        'images_reclaimable': images_reclaimable,
        'dangling_images': dangling_images,
        'unused_images': unused_images,
        'dangling_bytes': dangling_bytes,
        'unused_bytes': unused_bytes,
        'volumes_total': volumes_total,
        'volumes_active': volumes_active,
        'volumes_unused': len(unused_vols),
        'volumes_size': volumes_size,
        'volumes_reclaimable': volumes_reclaimable,
        'top_volumes': vol_list[:6],
        'unused_volumes': unused_vols,
        'build_cache_total': build_cache_total,
        'build_cache_size': build_cache_size,
        'build_cache_reclaimable': build_cache_reclaimable,
        'containers_total': containers_total,
        'containers_running': ctrs_running,
        'containers_stopped': ctrs_stopped,
        'containers_rw_size': containers_rw_size,
        'containers_reclaimable': containers_reclaimable,
        'total_disk_bytes': total_disk,
        'total_reclaimable_bytes': total_reclaimable,
        'safe_reclaimable_bytes': safe_reclaimable,
    }


def collect_docker_hygiene(timeout: float = 15.0, on_progress=None) -> dict:
    """
    Input:
      - Parameters:
          * timeout (float): Initial socket timeout in seconds for full
            GET /system/df (default 15.0).
          * on_progress (callable | None): Optional spinner progress callback
            accepting (pct=..., detail=...).
      - External Sources:
          * Local Unix socket: /var/run/docker.sock (DOCKER_SOCK) via HTTP
            GET /system/df and fallback GET /system/df?type=image&type=container&type=build-cache.

    Objective:
      Audit Docker Engine disk usage and stale artifacts without stalling
      startup on hosts with huge multi-terabyte local volumes.
      Processing rules:
        1. Verify DOCKER_SOCK readability; return ok=False error dict if
           inaccessible.
        2. Request full /system/df within timeout and parse via parse_docker_df().
        3. On socket/timeout expiry, automatically retry excluding volumes
           (setting volumes_skipped=True) so image/cache/container hygiene still
           succeeds quickly.
        4. Fail open on any remaining socket, HTTP, or JSON error by returning
           {'ok': False, 'error': ...}.

    Output:
      - Return (dict): Normalized hygiene summary from parse_docker_df(), or
        {'ok': False, 'error': str} when /var/run/docker.sock is unavailable or
        the query fails.
      - Side Effects: Performs read-only HTTP GET over /var/run/docker.sock and
        invokes on_progress() if provided.

    Example Output:
      {'ok': True, 'error': '', 'volumes_skipped': False, 'images_total': 22, 'total_disk_bytes': 26107000000, ...}
      {'ok': False, 'error': 'Cannot access /var/run/docker.sock'}
    """
    # ------------------------------------------------------------------
    # Step 1: Check socket access and define single-request Unix helper
    # ------------------------------------------------------------------
    if not os.access(DOCKER_SOCK, os.R_OK):
        return {'ok': False, 'error': f'Cannot access {DOCKER_SOCK}'}

    def _query(path: str, t: float):
        """Input: path (str), t (float) -> Objective: Issue GET request on DOCKER_SOCK and decode JSON response -> Output: parsed JSON dict."""
        conn = UnixHTTPConnection(DOCKER_SOCK, timeout=t)
        try:
            conn.request('GET', path)
            resp = conn.getresponse()
            body = resp.read().decode('utf-8', errors='replace')
            if resp.status != 200:
                raise RuntimeError(f'HTTP {resp.status}: {body[:160]}')
            return json.loads(body)
        finally:
            try:
                conn.close()
            except Exception:
                # Fail-open: ignore socket close errors during cleanup so the
                # response payload or primary exception is preserved.
                pass

    # ------------------------------------------------------------------
    # Step 2: Query full /system/df with automatic no-volume timeout fallback
    # ------------------------------------------------------------------
    if on_progress:
        on_progress(pct=20, detail='docker /system/df')
    try:
        data = _query('/system/df', timeout)
        if on_progress:
            on_progress(pct=95, detail='parsing storage')
        return parse_docker_df(data, volumes_skipped=False)
    except (socket.timeout, TimeoutError):
        if on_progress:
            on_progress(pct=60, detail='retrying without volumes')
        try:
            data = _query('/system/df?type=image&type=container&type=build-cache', 10.0)
            if on_progress:
                on_progress(pct=95, detail='parsing storage')
            return parse_docker_df(data, volumes_skipped=True)
        except Exception as e2:
            # Fail-open: surface fallback timeout/HTTP error in hygiene card
            # instead of crashing the overall version scan.
            return {'ok': False, 'error': f'Docker df timeout: {e2}'}
    except Exception as e:
        # Fail-open: record socket/daemon error explicitly so the UI renders an
        # unavailable hygiene badge while Compose checks continue normally.
        return {'ok': False, 'error': str(e)}


def collect_all(root_dir: Path = None, workers: int = 8, on_progress=None, host_wide: bool = False) -> dict:
    """
    Input:
      - Parameters:
          * root_dir (Path | None): Scoped stacks directory, or None for
            host-wide discovery.
          * workers (int): Maximum parallel threads for upstream registry
            queries (default 8; pool uses workers + 1 to include hygiene).
          * on_progress (callable | None): Optional progress callback receiving
            (pct=..., detail=...).
          * host_wide (bool): Force host-wide discovery even if root_dir is
            non-None (default False).
      - External Sources:
          * Docker containers via get_running_containers().
          * Local filesystem Compose files via discover_host_services() or
            discover_services().
          * Local Docker images via inspect_local_image().
          * Remote registries via inspect_upstream_image() and Docker storage
            via collect_docker_hygiene().
          * System clock: datetime.now() for updated_at.

    Objective:
      Run a complete end-to-end scan of all target services and Docker storage
      hygiene with deduplicated upstream queries executed concurrently in a
      ThreadPoolExecutor.
      Processing rules:
        1. Snapshot containers and discover services (host-wide or scoped).
        2. Deduplicate unpinned, error-free image references and inspect their
           local images once each.
        3. Fan out upstream registry checks alongside collect_docker_hygiene()
           concurrently, reporting live percentage progress as each completes.
        4. Combine cached upstream results with per-service container/local
           checks via check_item() and assemble the root telemetry envelope.

    Output:
      - Return (dict): Complete telemetry state with keys:
          * root_dir (Path | None), root_label (str), host_wide (bool),
            discovered_roots (list[str]), platform (str),
            services (list[dict]), hygiene (dict), updated_at (str).
      - Side Effects: Spawns worker threads, read-only Docker CLI/socket calls,
        HTTPS registry metadata requests, and invokes on_progress().

    Example Output:
      {
          'root_dir': Path('/home/hu5h/docker'),
          'root_label': '/home/hu5h/docker (host-wide)',
          'host_wide': True,
          'discovered_roots': ['/home/hu5h/docker'],
          'platform': 'linux/amd64',
          'services': [{'id': 'caddy/caddy', 'status_code': 'current', ...}],
          'hygiene': {'ok': True, 'total_disk_bytes': 24600000000, ...},
          'updated_at': '2026-12-19 12:00:00',
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Snapshot live containers and discover target services
    # ------------------------------------------------------------------
    if on_progress:
        on_progress(pct=5, detail='host containers & compose stacks' if (host_wide or root_dir is None) else 'compose files & containers')
    containers = get_running_containers()
    discovered_roots = []
    if host_wide or root_dir is None:
        items, discovered_roots = discover_host_services(containers, include_siblings=True)
        if len(discovered_roots) == 1:
            root_label = f'{discovered_roots[0]} (host-wide)'
        elif len(discovered_roots) > 1:
            root_label = f'host-wide ({len(discovered_roots)} stack roots)'
        else:
            root_label = 'host-wide (Docker Engine)'
    else:
        items = discover_services(root_dir)
        root_label = str(root_dir)
    plat = host_platform_key()

    # ------------------------------------------------------------------
    # Step 2: Deduplicate unpinned images and inspect local image store
    # ------------------------------------------------------------------
    local_by_img = {}
    unique_imgs = []
    seen = set()
    for it in items:
        img = it.get('image', '')
        if not img or it.get('parse_error') or '@sha256:' in img:
            continue
        if img not in seen:
            seen.add(img)
            unique_imgs.append(img)
            local_by_img[img] = inspect_local_image(img)

    # ------------------------------------------------------------------
    # Step 3: Fan out upstream queries and Docker storage df concurrently
    # ------------------------------------------------------------------
    total_work = len(unique_imgs) + 1
    pending_imgs = OrderedDict((img, img.split('/')[-1].split('@')[0][:22]) for img in unique_imgs)
    if on_progress:
        first_lbl = next(iter(pending_imgs.values()), 'docker storage')
        on_progress(pct=12, detail=f'{first_lbl} (0/{total_work})')

    upstream_cache = {}
    hygiene = None
    completed = 0
    with ThreadPoolExecutor(max_workers=workers + 1) as pool:
        hygiene_fut = pool.submit(collect_docker_hygiene)
        all_futs = {hygiene_fut: ('hygiene', None)}
        for img in unique_imgs:
            all_futs[pool.submit(inspect_upstream_image, img, plat, local_by_img[img])] = ('img', img)
        for fut in as_completed(all_futs):
            kind, img = all_futs[fut]
            if kind == 'hygiene':
                hygiene = fut.result()
                done_lbl = 'docker storage'
            else:
                upstream_cache[img] = fut.result()
                done_lbl = pending_imgs.pop(img, img.split('/')[-1].split('@')[0][:22])
            completed += 1
            if on_progress:
                on_progress(pct=12 + int((completed / max(1, total_work)) * 84), detail=f'{done_lbl} ({completed}/{total_work})')

    # ------------------------------------------------------------------
    # Step 4: Evaluate each service item and build telemetry envelope
    # ------------------------------------------------------------------
    results = [check_item(it, containers, plat, upstream_cache=upstream_cache) for it in items]
    if on_progress:
        on_progress(pct=100, detail='done')

    return {
        'root_dir': root_dir if not (host_wide or root_dir is None) else (discovered_roots[0] if len(discovered_roots) == 1 else None),
        'root_label': root_label,
        'host_wide': bool(host_wide or root_dir is None),
        'discovered_roots': [str(p) for p in discovered_roots],
        'platform': plat,
        'services': results,
        'hygiene': hygiene,
        'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def refresh_services(telemetry: dict, item_ids: list, on_progress=None):
    """
    Input:
      - Parameters:
          * telemetry (dict): Existing telemetry dict returned by collect_all()
            whose 'services' entries and 'updated_at' timestamp will be updated.
          * item_ids (list[str]): Service IDs (e.g. ['nextcloud/nextcloud']) to
            re-check against local Docker and upstream registries.
          * on_progress (callable | None): Optional progress callback receiving
            (pct=..., detail=...).
      - External Sources:
          * Docker containers via get_running_containers().
          * Local Docker images via inspect_local_image().
          * Remote registries via inspect_upstream_image().
          * System clock: datetime.now() for telemetry['updated_at'].

    Objective:
      Perform a fast targeted refresh for only the specified service IDs after
      a pull, recreate, restart, or manual single-service/stack re-check
      without rescanning untouched stacks.
      Processing rules:
        1. Snapshot containers and filter telemetry['services'] to item_ids.
        2. Deduplicate unpinned images among targets and query upstream in
           parallel (up to 6 worker threads).
        3. Replace matching service records in telemetry['services'] via
           check_item() and update telemetry['updated_at'].

    Output:
      - Return (None): Mutates telemetry in place.
      - Side Effects: Updates telemetry['services'] and telemetry['updated_at'],
        spawns read-only Docker/registry probes, and invokes on_progress().

    Example Output:
      None  # telemetry['services'] entries for item_ids refreshed in place
    """
    # ------------------------------------------------------------------
    # Step 1: Snapshot containers and collect unique target images
    # ------------------------------------------------------------------
    if on_progress:
        on_progress(pct=10, detail='containers & local images')
    containers = get_running_containers()
    plat = telemetry['platform']
    id_set = set(item_ids)
    targets = [r for r in telemetry['services'] if r['id'] in id_set]
    local_by_img = {}
    unique_imgs = []
    seen = set()
    for it in targets:
        img = it.get('image', '')
        if not img or it.get('parse_error') or '@sha256:' in img:
            continue
        if img not in seen:
            seen.add(img)
            unique_imgs.append(img)
            local_by_img[img] = inspect_local_image(img)

    # ------------------------------------------------------------------
    # Step 2: Query upstream manifests/metadata concurrently for targets
    # ------------------------------------------------------------------
    pending_imgs = OrderedDict((img, img.split('/')[-1].split('@')[0][:22]) for img in unique_imgs)
    if on_progress and unique_imgs:
        on_progress(pct=15, detail=f'{next(iter(pending_imgs.values()))} (0/{len(unique_imgs)})')

    upstream_cache = {}
    completed = 0
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(unique_imgs)))) as pool:
        fmap = {pool.submit(inspect_upstream_image, img, plat, local_by_img[img]): img for img in unique_imgs}
        for fut in as_completed(fmap):
            img = fmap[fut]
            upstream_cache[img] = fut.result()
            done_lbl = pending_imgs.pop(img, img.split('/')[-1].split('@')[0][:22])
            completed += 1
            if on_progress:
                on_progress(pct=15 + int((completed / max(1, len(unique_imgs))) * 80), detail=f'{done_lbl} ({completed}/{len(unique_imgs)})')

    # ------------------------------------------------------------------
    # Step 3: Re-evaluate matching service items in place
    # ------------------------------------------------------------------
    for idx, r in enumerate(telemetry['services']):
        if r['id'] in id_set:
            base = {k: r.get(k) for k in ('id', 'stack', 'service', 'container_name', 'image', 'compose_file', 'stack_dir', 'compose_project', 'standalone', 'parse_error')}
            telemetry['services'][idx] = check_item(base, containers, plat, upstream_cache=upstream_cache)
    telemetry['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if on_progress:
        on_progress(pct=100, detail='done')


################################################################################
# Stack Tree Builder (Folders for multi-service stacks + Update All bottom row)
################################################################################

def short_child_name(stack: str, service: str) -> str:
    """
    Input:
      - Parameters:
          * stack (str): Stack directory name (e.g. 'immich').
          * service (str): Compose service name (e.g. 'immich-server').
      - External Sources: None.

    Objective:
      Strip a redundant '<stack>-' prefix (case-insensitive) from child service
      names displayed beneath a stack folder so narrow overview columns stay
      scannable while keeping the full name if stripping would leave empty text.

    Output:
      - Return (str): Shortened child service name.
      - Side Effects: None (pure function).

    Example Output:
      'server'  # short_child_name('immich', 'immich-server')
      'cron'    # short_child_name('nextcloud', 'cron')
    """
    prefix = stack.lower() + '-'
    if service.lower().startswith(prefix) and len(service) > len(prefix):
        return service[len(prefix):]
    return service


def service_label(r: dict) -> str:
    """
    Input:
      - Parameters:
          * r (dict): Service telemetry dict containing keys 'stack' and
            'service'.
      - External Sources: None.

    Objective:
      Produce a concise flat display label for a service row: omit the stack
      prefix for '(standalone)' containers or single-service stacks where
      stack == service (case-insensitive); otherwise format '<stack>/<short>'.

    Output:
      - Return (str): Compact display identifier for tables and step logs.
      - Side Effects: None (pure function).

    Example Output:
      'caddy'           # stack='caddy', service='caddy'
      'ad-hoc-redis'    # stack='(standalone)', service='ad-hoc-redis'
      'nextcloud/cron'  # stack='nextcloud', service='cron'
    """
    st, sv = r['stack'], r['service']
    if st == '(standalone)' or st.lower() == sv.lower():
        return sv
    return f'{st}/{short_child_name(st, sv)}'


def group_stacks(services: list) -> list:
    """
    Input:
      - Parameters:
          * services (list[dict]): Ordered service telemetry dicts, each having
            a 'stack' string key.
      - External Sources: None.

    Objective:
      Group service telemetry records by stack name while preserving first-seen
      stack order and original intra-stack service order for tree rendering.

    Output:
      - Return (list[tuple[str, list[dict]]]): List of (stack_name, svcs) pairs.
      - Side Effects: None (pure function).

    Example Output:
      [('caddy', [{'id': 'caddy/caddy', ...}]), ('nextcloud', [{'id': 'nextcloud/nextcloud', ...}, {'id': 'nextcloud/cron', ...}])]
    """
    groups = OrderedDict()
    for r in services:
        groups.setdefault(r['stack'], []).append(r)
    return list(groups.items())


def stack_aggregate(stack_name: str, svcs: list) -> dict:
    """
    Input:
      - Parameters:
          * stack_name (str): Stack name shared by svcs.
          * svcs (list[dict]): Non-empty list of service telemetry records
            belonging to stack_name.
      - External Sources:
          * Module theme globals: GREEN, YELLOW, GRAY, RED, CYAN, BOLD, RESET.

    Objective:
      Roll up per-service container states and version statuses into a single
      folder-row aggregate descriptor with ANSI state/status badges and a
      concise breakdown string.
      Processing rules:
        1. Count running containers (up_cnt) and each status category (update,
           restart, error, pinned, current).
        2. Color the state badge green if all UP, yellow if partially UP, gray
           if 0 UP.
        3. Prioritize aggregate status severity: ERR > UPD > RST > CURRENT.

    Output:
      - Return (dict): Aggregate stack record with keys: stack, services,
        compose_file, up_cnt, upd_cnt, rst_cnt, err_cnt, state_badge,
        status_badge, summary_text.
      - Side Effects: None (pure function).

    Example Output:
      {
          'stack': 'nextcloud',
          'services': [...],
          'compose_file': '/home/hu5h/docker/nextcloud/docker-compose.yml',
          'up_cnt': 1,
          'upd_cnt': 2,
          'rst_cnt': 0,
          'err_cnt': 0,
          'state_badge': '\\033[38;5;221m● 1/2 UP\\033[0m',
          'status_badge': '\\033[38;5;221m\\033[1m■ 2 UPD\\033[0m',
          'summary_text': '2 upd',
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Tally container state and version status counters
    # ------------------------------------------------------------------
    up_cnt = sum(1 for r in svcs if r.get('state_code') == 'up')
    upd_cnt = sum(1 for r in svcs if r['status_code'] == 'update')
    rst_cnt = sum(1 for r in svcs if r['status_code'] == 'restart')
    err_cnt = sum(1 for r in svcs if r['status_code'] == 'error')
    pin_cnt = sum(1 for r in svcs if r['status_code'] == 'pinned')
    cur_cnt = sum(1 for r in svcs if r['status_code'] == 'current')

    # ------------------------------------------------------------------
    # Step 2: Format aggregate ANSI badges and summary text
    # ------------------------------------------------------------------
    if up_cnt == len(svcs):
        st_badge = f'{GREEN}● {up_cnt}/{len(svcs)} UP{RESET}'
    elif up_cnt > 0:
        st_badge = f'{YELLOW}● {up_cnt}/{len(svcs)} UP{RESET}'
    else:
        st_badge = f'{GRAY}○ 0/{len(svcs)} UP{RESET}'

    if err_cnt:
        stat_badge = f'{RED}■ {err_cnt} ERR{RESET}'
    elif upd_cnt:
        stat_badge = f'{YELLOW}{BOLD}■ {upd_cnt} UPD{RESET}'
    elif rst_cnt:
        stat_badge = f'{CYAN}{BOLD}■ {rst_cnt} RST{RESET}'
    else:
        stat_badge = f'{GREEN}■ CURRENT{RESET}'

    parts = []
    if cur_cnt: parts.append(f'{cur_cnt} cur')
    if upd_cnt: parts.append(f'{upd_cnt} upd')
    if rst_cnt: parts.append(f'{rst_cnt} rst')
    if pin_cnt: parts.append(f'{pin_cnt} pin')
    if err_cnt: parts.append(f'{err_cnt} err')

    return {
        'stack': stack_name,
        'services': svcs,
        'compose_file': svcs[0]['compose_file'],
        'up_cnt': up_cnt,
        'upd_cnt': upd_cnt,
        'rst_cnt': rst_cnt,
        'err_cnt': err_cnt,
        'state_badge': st_badge,
        'status_badge': stat_badge,
        'summary_text': ', '.join(parts) or '-',
    }


def build_overview_entries(telemetry: dict, updates_only: bool, collapsed_stacks: set, interactive: bool) -> list:
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry dict containing 'services' and
            optional 'hygiene'.
          * updates_only (bool): If True, filter displayed services to
            status_code in ('update', 'restart', 'error').
          * collapsed_stacks (set[str]): Stack names currently folded by user.
          * interactive (bool): If True, append the anchored 'update_all' and
            'hygiene' bottom action rows.
      - External Sources: None.

    Objective:
      Construct the flat, cursor-indexable list of rows for the Level 0
      Overview table, expanding multi-service stacks into collapsible folder
      headers + tree child rows ('mid'/'last') while rendering single-service
      stacks flat.

    Output:
      - Return (list[tuple[str, Any, dict]]): Ordered entry tuples of shapes:
          * ('service', svc_dict, {'tree': None | 'mid' | 'last'})
          * ('folder', stack_agg_dict, {'collapsed': bool})
          * ('update_all', outdated_list, {})   (interactive only)
          * ('hygiene', hygiene_dict, {})       (interactive only)
      - Side Effects: None (pure function).

    Example Output:
      [
          ('service', {'id': 'caddy/caddy', ...}, {'tree': None}),
          ('folder', {'stack': 'nextcloud', ...}, {'collapsed': False}),
          ('service', {'id': 'nextcloud/nextcloud', ...}, {'tree': 'mid'}),
          ('service', {'id': 'nextcloud/cron', ...}, {'tree': 'last'}),
          ('update_all', [...], {}),
          ('hygiene', {'ok': True, ...}, {}),
      ]
    """
    all_svcs = telemetry['services']
    shown = [r for r in all_svcs if r['status_code'] in ('update', 'restart', 'error')] if updates_only else all_svcs
    outdated = [r for r in all_svcs if r['status_code'] in ('update', 'restart')]

    entries = []
    for stack_name, svcs in group_stacks(shown):
        if len(svcs) == 1 and not (not updates_only and stack_name in collapsed_stacks):
            entries.append(('service', svcs[0], {'tree': None}))
        else:
            agg = stack_aggregate(stack_name, svcs)
            is_col = stack_name in collapsed_stacks
            entries.append(('folder', agg, {'collapsed': is_col}))
            if not is_col:
                for i, s in enumerate(svcs):
                    entries.append(('service', s, {'tree': 'last' if i == len(svcs) - 1 else 'mid'}))

    if interactive:
        entries.append(('update_all', outdated, {}))
        entries.append(('hygiene', telemetry.get('hygiene') or {'ok': False, 'error': 'not scanned'}, {}))
    return entries


################################################################################
# Live Streaming Subprocess Runner (No more "stalled" blank screens!)
################################################################################

################################################################################
# Live Streaming Runner (Bytes, Speed, Progress Bar + Failure Diagnosis)
################################################################################

DOCKER_SOCK = '/var/run/docker.sock'


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 client transport bound to a local AF_UNIX stream socket (e.g. /var/run/docker.sock)."""

    def __init__(self, sock_path: str, timeout: float = 300):
        """
        Input:
          - Parameters:
              * sock_path (str): Filesystem path to the Unix domain socket.
              * timeout (float): Socket I/O timeout in seconds (default 300).
          - External Sources: None.

        Objective:
          Initialize an HTTPConnection targeting 'localhost' while storing the
          Unix socket path used by connect().

        Output:
          - Return (None): Initializes instance attributes.
          - Side Effects: Sets self.sock_path and parent HTTPConnection state.

        Example Output:
          UnixHTTPConnection('/var/run/docker.sock', timeout=15.0)
        """
        super().__init__('localhost', timeout=timeout)
        self.sock_path = sock_path

    def connect(self):
        """
        Input:
          - Parameters: None (uses self.sock_path and self.timeout).
          - External Sources:
              * Local Unix domain socket at self.sock_path.

        Objective:
          Open an AF_UNIX SOCK_STREAM socket, apply self.timeout, connect to
          self.sock_path, and bind it to self.sock for HTTP/1.1 requests.

        Output:
          - Return (None): Populates self.sock on success; raises OSError on
            connection failure.
          - Side Effects: Opens a local Unix domain socket connection.

        Example Output:
          None  # self.sock connected to /var/run/docker.sock
        """
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.sock_path)
        self.sock = sock


def get_registry_auth_header(image_ref: str):
    """
    Input:
      - Parameters:
          * image_ref (str): Docker image reference whose target registry host
            will be matched against ~/.docker/config.json.
      - External Sources:
          * File (optional, read-only): ~/.docker/config.json (UTF-8 JSON).

    Objective:
      Construct the base64-encoded X-Registry-Auth JSON header required by
      Docker Engine POST /images/create when static basic-auth credentials are
      stored in ~/.docker/config.json.
      Processing rules:
        1. Return (None, False) if ~/.docker/config.json does not exist, fails
           to parse, or delegates credentials to external credsStore /
           credHelpers.
        2. Resolve the registry host (defaulting implicit Docker Hub refs to
           'https://index.docker.io/v1/') and look up its 'auth' entry.
        3. Decode username:password strictly in memory and base64-encode the
           Docker Engine auth JSON payload; fail open to (None, False) on
           malformed base64 or missing ':' separator.

    Output:
      - Return (tuple[str | None, bool]): (x_registry_auth_b64_or_None,
        use_cli_fallback_bool).
      - Side Effects: Read-only read of ~/.docker/config.json; credentials are
        never logged or printed.

    Example Output:
      ('eyJ1c2VybmFtZSI6IC4uLn0=', False)
      (None, False)
    """
    # ------------------------------------------------------------------
    # Step 1: Load ~/.docker/config.json and skip external cred helpers
    # ------------------------------------------------------------------
    cfg_path = os.path.expanduser('~/.docker/config.json')
    if not os.path.isfile(cfg_path):
        return None, False
    try:
        cfg = json.loads(Path(cfg_path).read_text(encoding='utf-8', errors='ignore'))
    except Exception:
        # Fail-open: unreadable or malformed ~/.docker/config.json falls back
        # to unauthenticated pull rather than crashing the pull step.
        return None, False

    if cfg.get('credsStore') or cfg.get('credHelpers'):
        # External credential helper configured — defer auth to docker CLI if needed
        return None, False

    auths = cfg.get('auths') or {}
    if not auths:
        return None, False

    # ------------------------------------------------------------------
    # Step 2: Match target registry host and encode X-Registry-Auth header
    # ------------------------------------------------------------------
    ref = image_ref.split('@', 1)[0]
    first = ref.split('/', 1)[0]
    if '.' in first or ':' in first or first == 'localhost':
        reg_host = first
    else:
        reg_host = 'https://index.docker.io/v1/'

    entry = auths.get(reg_host)
    if entry is None and reg_host in ('https://index.docker.io/v1/', 'docker.io', 'index.docker.io', 'registry-1.docker.io'):
        for k, v in auths.items():
            if 'docker.io' in k:
                entry = v
                break
    if not entry or not entry.get('auth'):
        return None, False

    try:
        decoded = base64.b64decode(entry['auth']).decode('utf-8', errors='ignore')
        user, pwd = decoded.split(':', 1)
        payload = json.dumps({'username': user, 'password': pwd, 'serveraddress': reg_host}).encode('utf-8')
        return base64.b64encode(payload).decode('ascii'), False
    except Exception:
        # Fail-open: invalid base64 or missing username:password delimiter
        # falls back to unauthenticated pull without leaking raw auth data.
        return None, False


def split_image_tag(image_ref: str):
    """
    Input:
      - Parameters:
          * image_ref (str): Docker image reference (may contain registry port
            like 'localhost:5000/app:v2', tag, or '@sha256:...' digest).
      - External Sources: None.

    Objective:
      Split image_ref into (fromImage, tag) query parameters expected by Docker
      Engine POST /images/create without confusing registry host ports (':5000')
      for image tags. Pinned '@sha256:' references return (image_ref, '');
      untagged references default tag to 'latest'.

    Output:
      - Return (tuple[str, str]): (fromImage, tag) pair.
      - Side Effects: None (pure function).

    Example Output:
      ('nginx', 'latest')
      ('localhost:5000/app', 'v2')
      ('redis:7@sha256:cccc...', '')
    """
    if '@sha256:' in image_ref:
        return image_ref, ''
    last_slash = image_ref.rfind('/')
    last_colon = image_ref.rfind(':')
    if last_colon > last_slash:
        return image_ref[:last_colon], image_ref[last_colon + 1:]
    return image_ref, 'latest'


def fmt_rate(bps: float) -> str:
    """
    Input:
      - Parameters:
          * bps (float): Transfer throughput in bytes per second.
      - External Sources: None.

    Objective:
      Format download throughput into a readable B/s, KB/s, or MB/s string for
      the live pull progress card, clamping non-positive rates to '0.0 MB/s'.

    Output:
      - Return (str): Formatted throughput string.
      - Side Effects: None (pure function).

    Example Output:
      '11.4 MB/s'
      '512 KB/s'
      '0.0 MB/s'
    """
    if bps <= 0:
        return '0.0 MB/s'
    if bps >= 1024 * 1024:
        return f'{bps / (1024 * 1024):.1f} MB/s'
    if bps >= 1024:
        return f'{bps / 1024:.0f} KB/s'
    return f'{int(bps)} B/s'


def fmt_bytes_precise(b: int) -> str:
    """
    Input:
      - Parameters:
          * b (int): Byte count (values <= 0 return '0 B').
      - External Sources: None.

    Objective:
      Format byte counts with higher precision than fmt_size() (2 decimals for
      GB, 1 decimal for MB, whole numbers for KB/B) for storage hygiene audits,
      pre-pull download estimates, and live transfer counters.

    Output:
      - Return (str): Human-readable binary byte size string.
      - Side Effects: None (pure function).

    Example Output:
      '2.34 GB'
      '469.8 MB'
      '0 B'
    """
    if b <= 0:
        return '0 B'
    if b >= 1024 ** 3:
        return f'{b / (1024 ** 3):.2f} GB'
    if b >= 1024 ** 2:
        return f'{b / (1024 ** 2):.1f} MB'
    if b >= 1024:
        return f'{b / 1024:.0f} KB'
    return f'{b} B'


def fmt_elapsed(sec: float) -> str:
    """
    Input:
      - Parameters:
          * sec (float): Elapsed wall-clock seconds (negative values clamped to
            0.0).
      - External Sources: None.

    Objective:
      Format elapsed task durations compactly for the live execution header and
      completion summary: '04.1s' under 60s, '1m 14.2s' under 1h, and
      '1h 01m 05s' at or above 3600s.

    Output:
      - Return (str): Formatted elapsed duration string.
      - Side Effects: None (pure function).

    Example Output:
      '00.0s'
      '1m 14.2s'
      '1h 01m 05s'
    """
    sec = max(0.0, float(sec))
    if sec >= 3600.0:
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = int(sec % 60)
        return f'{h}h {m:02d}m {s:02d}s'
    if sec >= 60.0:
        m = int(sec // 60)
        s = sec % 60.0
        return f'{m}m {s:04.1f}s'
    return f'{sec:04.1f}s'


def render_progress_bar(pct: float, width: int = 24) -> str:
    """
    Input:
      - Parameters:
          * pct (float): Percentage complete (clamped into [0.0, 100.0]).
          * width (int): Total bar width in terminal cells (default 24).
      - External Sources:
          * Module theme globals: CYAN, DARK_GRAY, RESET.

    Objective:
      Render a fixed-width single-cell block progress bar ('█' filled in CYAN,
      '░' remaining in DARK_GRAY) for live pull byte telemetry.

    Output:
      - Return (str): ANSI-styled progress bar string of visible width 'width'.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;117m████████████\\033[38;5;238m░░░░░░░░░░░░\\033[0m'
    """
    pct = max(0.0, min(100.0, pct))
    filled = int(round((pct / 100.0) * width))
    return f'{CYAN}{"█" * filled}{DARK_GRAY}{"░" * (width - filled)}{RESET}'


def diagnose_error(err_text: str, image: str = '', compose_file: str = '') -> dict:
    """
    Input:
      - Parameters:
          * err_text (str): Raw error message captured from Docker Engine HTTP
            response or subprocess output.
          * image (str): Associated Docker image reference (default '').
          * compose_file (str): Associated Compose file path (default '').
      - External Sources:
          * Module theme globals: YELLOW, RED, CYAN.

    Objective:
      Classify a pull, recreate, or prune error into an actionable diagnostic
      record distinguishing user-solvable host issues ('SOLVABLE'), Compose
      configuration errors ('COMPOSE MISTAKE'), transient network glitches
      ('TRANSIENT'), or generic 'UNKNOWN' errors, with concrete remediation
      commands.
      Processing rules:
        1. Match rate-limit (429/toomanyrequests) and auth (401/403/denied)
           errors as SOLVABLE.
        2. Match missing manifest/tag (404), host port conflicts, and Compose
           YAML/schema errors as COMPOSE MISTAKE (is_compose_bug=True).
        3. Match disk full ('no space left on device') as SOLVABLE and network
           timeouts/5xx/EOF as TRANSIENT; fall back to UNKNOWN with raw excerpt.

    Output:
      - Return (dict): Diagnosis record with keys:
          * category (str): 'SOLVABLE' | 'COMPOSE MISTAKE' | 'TRANSIENT' | 'UNKNOWN'.
          * cat_col (str): ANSI color code for the category badge.
          * title (str): Short root-cause headline used for grouping failures.
          * is_compose_bug (bool): True only when Compose config needs fixing.
          * cause (str): Plain-English explanation of the root cause.
          * fixes (list[str]): Ordered remediation steps.
      - Side Effects: None (pure function).

    Example Output:
      {
          'category': 'SOLVABLE',
          'cat_col': '\\033[38;5;221m',
          'title': 'Docker Hub Anonymous Pull Rate Limit (429 Too Many Requests)',
          'is_compose_bug': False,
          'cause': 'NOT a docker-compose mistake! ...',
          'fixes': ['Permanent fix (free): ...'],
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Check registry rate-limit and authentication errors
    # ------------------------------------------------------------------
    low = (err_text or '').lower()
    if '429' in low or 'toomanyrequests' in low or 'rate limit' in low:
        return {
            'category': 'SOLVABLE',
            'cat_col': YELLOW,
            'title': 'Docker Hub Anonymous Pull Rate Limit (429 Too Many Requests)',
            'is_compose_bug': False,
            'cause': 'NOT a docker-compose mistake! This host has no Docker Hub login (~/.docker/config.json), so Docker Hub caps anonymous pulls at 10 pulls/hour per IPv4.',
            'fixes': [
                'Permanent fix (free): run `docker login` once with a free Docker Hub account (raises limit from 10/hr -> 100-200 pulls/6h).',
                'No-account option: wait ~1 hour for the window to reset, then re-run Update All (dockver scans now use 0 pull quota).',
            ],
        }
    if 'unauthorized' in low or 'denied' in low or 'authentication required' in low or '401' in low or '403' in low:
        reg = image.split('/')[0] if '/' in image and '.' in image.split('/')[0] else 'registry'
        return {
            'category': 'SOLVABLE',
            'cat_col': YELLOW,
            'title': 'Registry Authentication Required',
            'is_compose_bug': False,
            'cause': f'Registry rejected unauthenticated pull for {image or "image"}.',
            'fixes': [
                f'Run `docker login {reg}` to authenticate this host.',
                f'Or verify the repository name is public in {compose_file or "compose file"}.',
            ],
        }

    # ------------------------------------------------------------------
    # Step 2: Check Compose / tag / disk / port configuration errors
    # ------------------------------------------------------------------
    if 'manifest unknown' in low or 'not found' in low or 'name unknown' in low or '404' in low:
        return {
            'category': 'COMPOSE MISTAKE',
            'cat_col': RED,
            'title': 'Image or Tag Does Not Exist Upstream (404)',
            'is_compose_bug': True,
            'cause': f'Upstream registry has no tag matching `{image}`. Tag may have been renamed, deprecated, or typoed.',
            'fixes': [
                f'Check the `image:` line in {compose_file or "compose file"} for typos or retired tags.',
                'Check upstream releases/tags page and update the tag in your compose file.',
            ],
        }
    if 'no space left on device' in low:
        return {
            'category': 'SOLVABLE',
            'cat_col': YELLOW,
            'title': 'Disk Full on Docker Storage Partition',
            'is_compose_bug': False,
            'cause': 'Root or Docker data filesystem ran out of free space while extracting layers.',
            'fixes': [
                'Reclaim unused images with `docker image prune -a` (or `docker system df` to inspect usage).',
            ],
        }
    if 'address already in use' in low or 'port is already allocated' in low:
        return {
            'category': 'COMPOSE MISTAKE',
            'cat_col': RED,
            'title': 'Host Port Conflict on Container Recreate',
            'is_compose_bug': True,
            'cause': 'Another process or container is already bound to a host port mapped in this compose file.',
            'fixes': [
                f'Inspect `ports:` in {compose_file or "compose file"} and check listeners with `ss -tulpn`.',
            ],
        }
    if 'yaml' in low or 'validating' in low or 'additional properties' in low or 'no such service' in low:
        return {
            'category': 'COMPOSE MISTAKE',
            'cat_col': RED,
            'title': 'Invalid Compose Configuration',
            'is_compose_bug': True,
            'cause': f'Docker Compose rejected syntax or schema in {compose_file or "compose file"}.',
            'fixes': [
                f'Validate manually with `docker compose -f {compose_file} config`.',
            ],
        }

    # ------------------------------------------------------------------
    # Step 3: Check transient network errors or return generic fallback
    # ------------------------------------------------------------------
    if any(k in low for k in ('timeout', 'timed out', 'temporary failure', 'no such host', 'connection reset', 'eof', '502', '503', '504')):
        return {
            'category': 'TRANSIENT',
            'cat_col': CYAN,
            'title': 'Temporary Network / Registry Glitch',
            'is_compose_bug': False,
            'cause': 'Registry connection timed out or dropped mid-transfer.',
            'fixes': [
                'Wait a few seconds and retry pulling this service.',
            ],
        }
    return {
        'category': 'UNKNOWN',
        'cat_col': RED,
        'title': 'Command Execution Error',
        'is_compose_bug': False,
        'cause': (err_text or 'Unknown error')[:160],
        'fixes': [
            f'Run manually in shell to inspect full trace: `docker compose -f {compose_file} pull`',
        ],
    }


def clean_stream_line(raw: str) -> str:
    """
    Input:
      - Parameters:
          * raw (str): Raw output line from a streaming subprocess (may include
            carriage returns '\\r' and ANSI escape codes).
      - External Sources:
          * Module regex constant ANSI_RE.

    Objective:
      Sanitize a streaming subprocess line by taking the final carriage-return
      segment, stripping ANSI CSI sequences, and trimming outer whitespace so
      the live log tail stays clean inside fixed-width card rows.

    Output:
      - Return (str): Cleaned single-line plain string (may be '').
      - Side Effects: None (pure function).

    Example Output:
      'Container caddy Started'
    """
    s = raw.replace('\r', '\n').splitlines()
    text = s[-1] if s else ''
    return ANSI_RE.sub('', text).strip()


def run_streaming_steps(steps: list, title: str, layout: dict):
    """
    Input:
      - Parameters:
          * steps (list[dict]): Ordered execution plan entries built by
            build_action_steps_and_meta() or build_hygiene_action_meta(). Each
            dict specifies 'kind' ('pull'|'compose'|'prune'), 'label', 'cmd',
            and optional 'note', 'image', 'compose_file', 'key', 'depends_on'.
          * title (str): Header title rendered in the live execution card.
          * layout (dict): Layout dictionary from compute_layout() providing
            'inner_w'.
      - External Sources:
          * Local Docker socket: /var/run/docker.sock (POST /images/create)
            when R/W accessible for 'pull' steps.
          * Subprocess execution: step['cmd'] via subprocess.Popen (shell=False,
            COMPOSE_ANSI=never) for compose/prune steps or socket fallback.
          * Terminal stdout: sys.stdout (live full-screen redraws).
          * Wall clock: time.time(), time.sleep(0.5) on completion.

    Objective:
      Execute a multi-step pull, recreate, restart, or cleanup workflow while
      streaming real-time progress to the terminal so no operation ever looks
      stalled.
      Processing rules:
        1. Render a thread-safe live card (draw()) showing cumulative elapsed
           time, scrolling step checklist, live byte/MB/s transfer meter, layer
           counters, and rolling 10-line output tail.
        2. Route 'pull' steps over /var/run/docker.sock JSON event streams with
           an 80ms background Braille ticker thread, computing rolling 3-second
           download throughput and per-layer states.
        3. Route non-pull steps (or pulls without socket access) through
           non-blocking Popen + select() line streaming.
        4. Track failed step keys so dependent 'compose' up -d steps are
           automatically skipped if their pull fails; classify every failure
           via diagnose_error() and return a structured summary tuple.

    Output:
      - Return (tuple[bool, str, list[dict], int]):
          * all_ok (bool): True iff zero steps failed.
          * summary_msg (str): One-line completion or failure banner.
          * failure_records (list[dict]): Structured failure records with
            label, image, compose_file, error, and diag dict.
          * total_dl_bytes (int): Cumulative downloaded layer bytes across the
            session.
      - Side Effects: Pulls Docker images, recreates/restarts containers, or
        prunes Docker resources according to steps; writes ANSI frames to
        sys.stdout.

    Example Output:
      (True, 'Completed 2 steps in 04.6s · Downloaded 48.2 MB.', [], 50541363)
      (False, '1 failure(s) in 02.1s — press f to view failure report & solutions.', [{'label': 'caddy (pull)', ...}], 0)
    """
    # ------------------------------------------------------------------
    # Step 1: Initialize shared execution state, step statuses, and locks
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    indent = '  '
    step_states  = ['queued'] * len(steps)   # queued | running | ok | fail | skipped
    step_metrics = [''] * len(steps)         # e.g. "4.2s · 48.2 MB @ 11.4 MB/s"
    log_tail     = []
    failures     = []
    failed_keys  = set()
    total_session_bytes = 0
    session_t0 = time.time()
    spin_i = 0
    draw_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Step 2: Define live execution card renderer and socket/CLI runners
    # ------------------------------------------------------------------
    def draw(cur_idx: int, cur_elapsed: float, dl_info: dict = None):
        """Input: cur_idx, cur_elapsed, dl_info -> Objective: Render live step checklist, transfer bar, and output tail to stdout under draw_lock -> Output: None."""
        nonlocal spin_i
        with draw_lock:
            # Step 2a: Render card header and sliding 9-step checklist window
            spin = SPINNER_FRAMES[spin_i % len(SPINNER_FRAMES)]
            spin_i += 1
            total_elapsed = max(0.0, time.time() - session_t0)
            lines = []
            sess_dl_str = f' · Total DL: {fmt_bytes_precise(total_session_bytes + (dl_info["dl_cur"] if dl_info else 0))}' if (total_session_bytes or (dl_info and dl_info['dl_cur'])) else ''
            lines.append(f'  {BOLD}{CYAN}dockver{RESET} {GRAY}v{VERSION}{RESET}  {DARK_GRAY}│{RESET}  {YELLOW}{BOLD}Executing Live Task{RESET}{GRAY}{sess_dl_str}{RESET}')
            lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
            lines.append(render_full_span_row(
                f'{BOLD}{WHITE}{title}{RESET}   {CYAN}[{spin} Step {min(cur_idx + 1, len(steps))}/{len(steps)} · {fmt_elapsed(total_elapsed)}]{RESET}',
                inner_w, DARK_GRAY, indent
            ))
            lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

            max_steps_shown = 9
            start_s = max(0, min(cur_idx - 4, len(steps) - max_steps_shown))
            end_s = min(len(steps), start_s + max_steps_shown)
            for idx in range(start_s, end_s):
                st = step_states[idx]
                lbl = steps[idx]['label']
                note = steps[idx].get('note', '')
                if st == 'ok':
                    icon = f'{GREEN}■{RESET}'
                    tail = f'{GREEN}DONE{RESET} {GRAY}({step_metrics[idx]}){RESET}'
                elif st == 'fail':
                    icon = f'{RED}■{RESET}'
                    tail = f'{RED}FAILED{RESET} {GRAY}({step_metrics[idx]}){RESET}'
                elif st == 'skipped':
                    icon = f'{DARK_GRAY}·{RESET}'
                    tail = f'{DARK_GRAY}skipped (pull failed){RESET}'
                elif st == 'running':
                    icon = f'{YELLOW}{BOLD}{spin}{RESET}'
                    tail = f'{YELLOW}RUNNING ({cur_elapsed:0.1f}s){RESET}  {GRAY}{note}{RESET}'
                else:
                    icon = f'{DARK_GRAY}○{RESET}'
                    tail = f'{DARK_GRAY}queued{RESET}'
                lines.append(render_full_span_row(f'  {icon} {WHITE if st == "running" else GRAY}{lbl:<28}{RESET}  {tail}', inner_w, DARK_GRAY, indent))

            # Step 2b: Render transfer progress meter, rolling output tail, and flush
            lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
            if dl_info:
                cur_b = dl_info['dl_cur']
                tot_b = dl_info['dl_tot']
                spd   = dl_info['speed']
                phase = dl_info['phase']
                if tot_b > 0:
                    pct = (cur_b / tot_b) * 100.0
                    bar = render_progress_bar(pct, width=24)
                    lines.append(render_full_span_row(
                        f'{BOLD}{WHITE}Transfer:{RESET} [{bar}] {WHITE}{pct:5.1f}%{RESET}  '
                        f'{CYAN}{fmt_bytes_precise(cur_b)} / {fmt_bytes_precise(tot_b)}{RESET}  '
                        f'{YELLOW}@ {fmt_rate(spd)}{RESET}',
                        inner_w, DARK_GRAY, indent
                    ))
                else:
                    lines.append(render_full_span_row(
                        f'{BOLD}{WHITE}Transfer:{RESET} {CYAN}{phase}{RESET}  '
                        f'{GRAY}(waiting for layer byte totals...){RESET}',
                        inner_w, DARK_GRAY, indent
                    ))
                lines.append(render_full_span_row(
                    f'{GRAY}Layers:   {RESET}{CYAN}{dl_info["n_dl"]} downloading{RESET} {DARK_GRAY}·{RESET} '
                    f'{YELLOW}{dl_info["n_ext"]} extracting{RESET} {DARK_GRAY}·{RESET} '
                    f'{GREEN}{dl_info["n_done"]} complete{RESET} {DARK_GRAY}·{RESET} '
                    f'{GRAY}{dl_info["n_cached"]} cached{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
            else:
                cmd_disp = ' '.join(steps[cur_idx]['cmd']) if (0 <= cur_idx < len(steps) and steps[cur_idx].get('cmd')) else ''
                lines.append(render_full_span_row(f'{GRAY}$ {cmd_disp}{RESET}', inner_w, DARK_GRAY, indent))

            lines.append(render_full_span_row(f'{BOLD}{CYAN}Live Output:{RESET}', inner_w, DARK_GRAY, indent))
            shown_logs = log_tail[-10:] if log_tail else ['Starting...']
            for lg in shown_logs:
                lines.append(render_full_span_row(f'  {GRAY}{lg}{RESET}', inner_w, DARK_GRAY, indent))
            for _ in range(max(0, 10 - len(shown_logs))):
                lines.append(render_full_span_row('', inner_w, DARK_GRAY, indent))

            lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))

            buf = ['\033[H']
            for ln in lines:
                buf.append(f'{ln}\033[K\r\n')
            buf.append('\033[J')
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

    def run_socket_pull(idx: int, step: dict):
        """Input: idx (int), step (dict) -> Objective: Stream POST /images/create JSON layer events over DOCKER_SOCK with live byte/speed ticker -> Output: (ok, err_msg, dl_bytes, elapsed)."""
        nonlocal total_session_bytes
        # Step 2c: Build /images/create query path, optional auth header, and ticker state
        image_ref = step['image']
        from_img, tag = split_image_tag(image_ref)
        auth_b64, _ = get_registry_auth_header(image_ref)
        t0 = time.time()

        params = {'fromImage': from_img}
        if tag:
            params['tag'] = tag
        path = '/images/create?' + urllib.parse.urlencode(params)
        headers = {}
        if auth_b64:
            headers['X-Registry-Auth'] = auth_b64

        layers_dl  = {}   # layer_id -> (cur, tot)
        layers_st  = {}   # layer_id -> status_str
        speed_hist = []   # list of (timestamp, total_bytes)
        phase_msg  = f'Connecting to registry for {image_ref}...'
        err_msg    = ''
        last_draw  = 0.0

        state_lock = threading.Lock()
        pull_done  = threading.Event()

        def make_dl_info(now: float):
            """Input: now (float) -> Objective: Snapshot layer byte totals, 3s rolling speed, and per-state layer counts under state_lock -> Output: dl_info dict."""
            with state_lock:
                dl_cur = sum(v[0] for v in layers_dl.values())
                dl_tot = sum(v[1] for v in layers_dl.values())
                speed_hist.append((now, dl_cur))
                # Keep 3-second rolling speed window
                cutoff = now - 3.0
                while len(speed_hist) > 2 and speed_hist[0][0] < cutoff:
                    speed_hist.pop(0)
                dt = now - speed_hist[0][0]
                spd = (dl_cur - speed_hist[0][1]) / dt if dt > 0.25 else (dl_cur / max(0.1, now - t0))
                n_dl = sum(1 for v in layers_st.values() if v == 'Downloading')
                n_ext = sum(1 for v in layers_st.values() if v == 'Extracting')
                n_done = sum(1 for v in layers_st.values() if v in ('Pull complete', 'Download complete', 'Verifying Checksum'))
                n_cached = sum(1 for v in layers_st.values() if v == 'Already exists')
                cur_phase = phase_msg
            return {
                'dl_cur': dl_cur, 'dl_tot': dl_tot, 'speed': max(0.0, spd),
                'phase': cur_phase, 'n_dl': n_dl, 'n_ext': n_ext, 'n_done': n_done, 'n_cached': n_cached,
            }

        def _pull_ticker():
            """Input: None -> Objective: Keep Braille spinner and elapsed timer animating at 80ms cadence during quiet socket intervals -> Output: None."""
            while not pull_done.wait(0.08):
                now_t = time.time()
                draw(idx, now_t - t0, make_dl_info(now_t))

        # Step 2d: Stream JSON layer progress lines from Docker Engine socket
        draw(idx, 0.0, make_dl_info(t0))
        ticker = threading.Thread(target=_pull_ticker, daemon=True)
        ticker.start()
        conn = UnixHTTPConnection(DOCKER_SOCK, timeout=300)
        try:
            conn.request('POST', path, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                body = resp.read().decode('utf-8', errors='ignore')
                try:
                    err_msg = json.loads(body).get('message', body)
                except Exception:
                    # Fail-open: non-JSON HTTP error body falls back to raw
                    # text or status code so the diagnosis card still has text.
                    err_msg = body or f'HTTP {resp.status}'
                return False, err_msg.strip(), 0, time.time() - t0

            while True:
                raw_ln = resp.readline()
                if not raw_ln:
                    break
                txt = raw_ln.decode('utf-8', errors='ignore').strip()
                if not txt:
                    continue
                try:
                    ev = json.loads(txt)
                except json.JSONDecodeError:
                    with draw_lock:
                        log_tail.append(txt)
                    continue

                if ev.get('error') or ev.get('errorDetail'):
                    err_msg = ev.get('error') or (ev.get('errorDetail') or {}).get('message', 'pull error')
                    with draw_lock:
                        log_tail.append(f'ERROR: {err_msg}')
                    break

                lid = ev.get('id', '')
                st  = ev.get('status', '')
                pd  = ev.get('progressDetail') or {}

                with state_lock:
                    if lid and st:
                        layers_st[lid] = st
                        if st == 'Downloading':
                            c = int(pd.get('current') or 0)
                            t = int(pd.get('total') or 0)
                            prev_c, prev_t = layers_dl.get(lid, (0, 0))
                            layers_dl[lid] = (max(prev_c, c), max(prev_t, t))
                            phase_msg = f'Downloading {image_ref}'
                        elif st in ('Download complete', 'Verifying Checksum', 'Extracting', 'Pull complete'):
                            prev_c, prev_t = layers_dl.get(lid, (0, 0))
                            if prev_t > 0:
                                layers_dl[lid] = (prev_t, prev_t)
                            if st == 'Extracting':
                                phase_msg = f'Extracting layers ({lid[:8]})'
                        elif st == 'Already exists':
                            with draw_lock:
                                log_tail.append(f'{lid[:12]}: Already exists')
                        elif st not in ('Waiting', 'Downloading', 'Extracting'):
                            with draw_lock:
                                log_tail.append(f'{lid[:12]}: {st}')
                    elif st:
                        phase_msg = st
                        with draw_lock:
                            log_tail.append(st)

                with draw_lock:
                    if len(log_tail) > 80:
                        log_tail[:] = log_tail[-60:]

                now = time.time()
                if now - last_draw >= 0.08:
                    draw(idx, now - t0, make_dl_info(now))
                    last_draw = now

            pull_done.set()
            ticker.join(timeout=0.5)
            elapsed = time.time() - t0
            final_info = make_dl_info(time.time())
            draw(idx, elapsed, final_info)
            dl_bytes = final_info['dl_cur']
            if err_msg:
                return False, err_msg.strip(), dl_bytes, elapsed
            total_session_bytes += dl_bytes
            return True, '', dl_bytes, elapsed
        except Exception as e:
            # Fail-closed on step: record exact socket/stream exception as a
            # failed pull so dependent compose up -d steps are skipped and the
            # error is diagnosed in the failure report.
            return False, str(e), 0, time.time() - t0
        finally:
            pull_done.set()
            ticker.join(timeout=0.5)
            try:
                conn.close()
            except Exception:
                # Fail-open: ignore socket close errors during teardown so the
                # pull status return value is never masked.
                pass

    def run_cli_step(idx: int, step: dict):
        """Input: idx (int), step (dict) -> Objective: Run step['cmd'] via non-blocking Popen + select() while streaming output lines -> Output: (ok, err_summary, 0, elapsed)."""
        # Step 2e: Launch subprocess with COMPOSE_ANSI=never and non-blocking stdout
        t0 = time.time()
        draw(idx, 0.0, None)
        step_lines = []
        try:
            env = dict(os.environ)
            env['COMPOSE_ANSI'] = 'never'
            proc = subprocess.Popen(
                step['cmd'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, env=env,
            )
            fd_out = proc.stdout.fileno()
            os.set_blocking(fd_out, False)
            partial = ''
            last_draw = 0.0
            # Step 2f: Poll stdout at 80ms cadence until process exits and drain remainder
            while True:
                rlist, _, _ = select.select([fd_out], [], [], 0.08)
                if rlist:
                    try:
                        chunk = os.read(fd_out, 4096).decode('utf-8', errors='ignore')
                    except BlockingIOError:
                        chunk = ''
                    if chunk:
                        partial += chunk
                        while '\n' in partial or '\r' in partial:
                            m = re.search(r'[\r\n]', partial)
                            line_raw = partial[:m.start()]
                            partial = partial[m.end():]
                            cleaned = clean_stream_line(line_raw)
                            if cleaned:
                                log_tail.append(cleaned)
                                step_lines.append(cleaned)
                                if len(log_tail) > 80:
                                    log_tail[:] = log_tail[-60:]
                now = time.time()
                if now - last_draw >= 0.08:
                    draw(idx, now - t0, None)
                    last_draw = now
                if proc.poll() is not None:
                    try:
                        rem = proc.stdout.read() or ''
                    except Exception:
                        # Fail-open: trailing pipe read after process exit may
                        # raise on closed/non-blocking fd; retain lines already read.
                        rem = ''
                    partial += rem
                    for ln in re.split(r'[\r\n]+', partial):
                        c = clean_stream_line(ln)
                        if c:
                            log_tail.append(c)
                            step_lines.append(c)
                    break
            rc = proc.wait()
            try:
                proc.stdout.close()
            except Exception:
                # Fail-open: ignore pipe close error after process has exited.
                pass
            elapsed = time.time() - t0
            draw(idx, elapsed, None)
            if rc == 0:
                return True, '', 0, elapsed
            err_summary = ' | '.join(step_lines[-3:]) if step_lines else f'exit code {rc}'
            return False, err_summary, 0, elapsed
        except Exception as e:
            # Fail-closed on step: report spawn/IO error as a failed step so
            # dependent steps are skipped and surfaced in failure diagnosis.
            return False, str(e), 0, time.time() - t0

    # ------------------------------------------------------------------
    # Step 3: Execute steps in order, enforcing pull -> compose dependencies
    # ------------------------------------------------------------------
    use_socket = os.access(DOCKER_SOCK, os.R_OK | os.W_OK)

    for idx, step in enumerate(steps):
        dep = step.get('depends_on')
        if dep and dep in failed_keys:
            step_states[idx] = 'skipped'
            draw(idx, 0.0, None)
            continue

        step_states[idx] = 'running'
        log_tail.append(f'--- {step["label"]}: {step.get("note", "")} ---')

        if step.get('kind') == 'pull' and use_socket and step.get('image'):
            ok, err_msg, dl_bytes, elapsed = run_socket_pull(idx, step)
        else:
            ok, err_msg, dl_bytes, elapsed = run_cli_step(idx, step)

        if ok:
            step_states[idx] = 'ok'
            if dl_bytes > 0:
                avg_spd = dl_bytes / max(0.1, elapsed)
                step_metrics[idx] = f'{elapsed:.1f}s · {fmt_bytes_precise(dl_bytes)} @ {fmt_rate(avg_spd)}'
            else:
                step_metrics[idx] = f'{elapsed:.1f}s'
        else:
            step_states[idx] = 'fail'
            step_metrics[idx] = f'{elapsed:.1f}s'
            if step.get('key'):
                failed_keys.add(step['key'])
            diag = diagnose_error(err_msg, step.get('image', ''), step.get('compose_file', ''))
            failures.append({
                'label': step['label'],
                'image': step.get('image', ''),
                'compose_file': step.get('compose_file', ''),
                'error': err_msg,
                'diag': diag,
            })
        draw(idx, elapsed, None)

    # ------------------------------------------------------------------
    # Step 4: Pause briefly on final frame and return session summary
    # ------------------------------------------------------------------
    total_elapsed = max(0.0, time.time() - session_t0)
    time.sleep(0.5)
    dl_suffix = f' · Downloaded {fmt_bytes_precise(total_session_bytes)}' if total_session_bytes > 0 else ''
    if not failures:
        return True, f'Completed {len(steps)} step{"s" if len(steps) != 1 else ""} in {fmt_elapsed(total_elapsed)}{dl_suffix}.', [], total_session_bytes
    return False, f'{len(failures)} failure(s) in {fmt_elapsed(total_elapsed)}{dl_suffix} — press f to view failure report & solutions.', failures, total_session_bytes


################################################################################
# Service / Stack / Update-All Actions & Metadata
################################################################################

def get_service_actions(r: dict) -> list:
    """
    Input:
      - Parameters:
          * r (dict): Service telemetry dict (checks 'compose_file' to
            distinguish Compose-managed services from standalone containers).
      - External Sources: None.

    Objective:
      Return the ordered Level 1 action menu for a single service or standalone
      container. Standalone containers (empty compose_file) omit 'pull_up'
      because docker compose cannot recreate a 'docker run' container in place.

    Output:
      - Return (list[tuple[str, str]]): List of (action_key, display_label)
        pairs ending with ('back', '[b] Back to Overview').
      - Side Effects: None (pure function).

    Example Output:
      [
          ('pull', '[p] Pull Upstream Image Only (no restart)'),
          ('pull_up', '[u] Pull & Recreate Container (apply update)'),
          ('restart', '[s] Restart / Recreate Service Container'),
          ('toggle_logs', '[l] Toggle Recent Container Logs (last 20 lines)'),
          ('toggle_raw', '[i] Toggle Full OCI Labels & Digests'),
          ('recheck', '[r] Re-check This Service Against Upstream'),
          ('back', '[b] Back to Overview'),
      ]
    """
    if not r.get('compose_file'):
        return [
            ('pull',         '[p] Pull Upstream Image Only (no restart)'),
            ('restart',      '[s] Restart Container (docker restart)'),
            ('toggle_logs',  '[l] Toggle Recent Container Logs (last 20 lines)'),
            ('toggle_raw',   '[i] Toggle Full OCI Labels & Digests'),
            ('recheck',      '[r] Re-check This Container Against Upstream'),
            ('back',         '[b] Back to Overview'),
        ]
    return [
        ('pull',         '[p] Pull Upstream Image Only (no restart)'),
        ('pull_up',      '[u] Pull & Recreate Container (apply update)'),
        ('restart',      '[s] Restart / Recreate Service Container'),
        ('toggle_logs',  '[l] Toggle Recent Container Logs (last 20 lines)'),
        ('toggle_raw',   '[i] Toggle Full OCI Labels & Digests'),
        ('recheck',      '[r] Re-check This Service Against Upstream'),
        ('back',         '[b] Back to Overview'),
    ]


def get_stack_actions(agg: dict) -> list:
    """
    Input:
      - Parameters:
          * agg (dict): Stack aggregate dict from stack_aggregate() containing
            'stack' and 'compose_file'.
      - External Sources: None.

    Objective:
      Return the ordered Level 1 action menu for a multi-service stack folder,
      omitting Compose-driven 'stack_update' when the folder represents
      '(standalone)' containers without a Compose file.

    Output:
      - Return (list[tuple[str, str]]): List of (action_key, display_label)
        pairs ending with ('back', '[b] Back to Overview').
      - Side Effects: None (pure function).

    Example Output:
      [
          ('stack_pull', '[p] Pull All Images in nextcloud/ (no restart)'),
          ('stack_update', '[u] Smart Update nextcloud/ (pull all · recreate running only)'),
          ('stack_recheck', '[r] Re-check All Services in nextcloud/ Upstream'),
          ('back', '[b] Back to Overview'),
      ]
    """
    if not agg.get('compose_file'):
        return [
            ('stack_pull',    f'[p] Pull All Images in {agg["stack"]}/ (no restart)'),
            ('stack_recheck', f'[r] Re-check All Containers in {agg["stack"]}/ Upstream'),
            ('back',          '[b] Back to Overview'),
        ]
    return [
        ('stack_pull',    f'[p] Pull All Images in {agg["stack"]}/ (no restart)'),
        ('stack_update',  f'[u] Smart Update {agg["stack"]}/ (pull all · recreate running only)'),
        ('stack_recheck', f'[r] Re-check All Services in {agg["stack"]}/ Upstream'),
        ('back',          '[b] Back to Overview'),
    ]


def get_hygiene_actions(hyg: dict) -> list:
    """
    Input:
      - Parameters:
          * hyg (dict): Parsed Docker storage hygiene dict from
            parse_docker_df() (or empty dict if unavailable).
      - External Sources: None.

    Objective:
      Build the ordered Level 1 cleanup action menu annotated with current
      dangling image, unused tagged image, build cache, and unattached volume
      counts and reclaimable byte sizes.

    Output:
      - Return (list[tuple[str, str]]): List of 7 (action_key, display_label)
        entries covering prune_dangling, prune_unused_images,
        prune_build_cache, prune_safe_all, prune_volumes, hygiene_refresh, and
        back.
      - Side Effects: None (pure function).

    Example Output:
      [
          ('prune_dangling', '[d] Prune Dangling Images Only (1 <none> · 1.86 GB)'),
          ('prune_unused_images', '[i] Prune All Unused Images (1 dangling + 1 unused · 5.59 GB)'),
          ('prune_build_cache', '[b] Prune Unused Build Cache (286.1 MB)'),
          ('prune_safe_all', '[x] Safe Cleanup (Dangling Images + Build Cache)'),
          ('prune_volumes', '[v] Prune Unused Local Volumes (1 unattached · 953.7 MB)'),
          ('hygiene_refresh', '[r] Refresh Storage & Stale Telemetry'),
          ('back', '[Esc] Back to Overview'),
      ]
    """
    dang_n = len(hyg.get('dangling_images') or [])
    unus_n = len(hyg.get('unused_images') or [])
    bc_sz  = hyg.get('build_cache_reclaimable', 0)
    vol_n  = hyg.get('volumes_unused', 0)
    dang_s = fmt_bytes_precise(hyg.get('dangling_bytes', 0)) if dang_n else '0 B'
    im_rec = fmt_bytes_precise(hyg.get('images_reclaimable', 0))
    bc_s   = fmt_bytes_precise(bc_sz) if bc_sz else '0 B'
    vol_s  = fmt_bytes_precise(hyg.get('volumes_reclaimable', 0)) if vol_n else '0 B'
    return [
        ('prune_dangling',      f'[d] Prune Dangling Images Only ({dang_n} <none> · {dang_s})'),
        ('prune_unused_images', f'[i] Prune All Unused Images ({dang_n} dangling + {unus_n} unused · {im_rec})'),
        ('prune_build_cache',   f'[b] Prune Unused Build Cache ({bc_s})'),
        ('prune_safe_all',      '[x] Safe Cleanup (Dangling Images + Build Cache)'),
        ('prune_volumes',       f'[v] Prune Unused Local Volumes ({vol_n} unattached · {vol_s})'),
        ('hygiene_refresh',     '[r] Refresh Storage & Stale Telemetry'),
        ('back',                '[Esc] Back to Overview'),
    ]


def build_hygiene_action_meta(act_key: str, hyg: dict) -> dict:
    """
    Input:
      - Parameters:
          * act_key (str): Hygiene cleanup action identifier
            ('prune_dangling', 'prune_unused_images', 'prune_build_cache',
            'prune_safe_all', or 'prune_volumes').
          * hyg (dict): Parsed Docker hygiene dict from parse_docker_df().
      - External Sources:
          * Module theme globals: GREEN, YELLOW, RED, RESET.

    Objective:
      Build the Level 2 Action Checkpoint specification (title, risk badge,
      command preview, plain-English explanation, impact summary, and exact
      argv step list) for a Docker storage prune operation. Returns {} for
      unknown action keys.

    Output:
      - Return (dict): Checkpoint metadata dict with keys title, risk, cmd_str,
        info, impact, steps (list[dict]), refresh_ids (empty list), or {} if
        act_key is unrecognized.
      - Side Effects: None (pure function).

    Example Output:
      {
          'title': 'Prune Dangling Images (1 untagged · ~1.86 GB)',
          'risk': '\\033[38;5;150m■ SAFE — Removes untagged <none>:<none> layers only\\033[0m',
          'cmd_str': 'docker image prune -f',
          'info': 'Deletes orphaned untagged image layers ...',
          'impact': 'Zero downtime. No containers or named images are affected.',
          'steps': [{'kind': 'prune', 'label': 'docker image prune', 'note': 'removing dangling <none> images', 'cmd': ['docker', 'image', 'prune', '-f']}],
          'refresh_ids': [],
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Format live reclaimable counts and byte estimates
    # ------------------------------------------------------------------
    dang_n = len(hyg.get('dangling_images') or [])
    unus_n = len(hyg.get('unused_images') or [])
    im_rec = fmt_bytes_precise(hyg.get('images_reclaimable', 0))
    dang_s = fmt_bytes_precise(hyg.get('dangling_bytes', 0))
    bc_s   = fmt_bytes_precise(hyg.get('build_cache_reclaimable', 0))
    vol_n  = hyg.get('volumes_unused', 0)
    vol_s  = fmt_bytes_precise(hyg.get('volumes_reclaimable', 0))

    # ------------------------------------------------------------------
    # Step 2: Construct risk-labeled checkpoint metadata and argv steps
    # ------------------------------------------------------------------
    if act_key == 'prune_dangling':
        return {
            'title': f'Prune Dangling Images ({dang_n} untagged · ~{dang_s})',
            'risk': f'{GREEN}■ SAFE — Removes untagged <none>:<none> layers only{RESET}',
            'cmd_str': 'docker image prune -f',
            'info': 'Deletes orphaned untagged image layers left behind by previous pulls and updates. Active and tagged images are untouched.',
            'impact': 'Zero downtime. No containers or named images are affected.',
            'steps': [{'kind': 'prune', 'label': 'docker image prune', 'note': 'removing dangling <none> images',
                       'cmd': ['docker', 'image', 'prune', '-f']}],
            'refresh_ids': [],
        }
    if act_key == 'prune_unused_images':
        return {
            'title': f'Prune All Unused Images ({dang_n + unus_n} images · ~{im_rec})',
            'risk': f'{YELLOW}■ MODERATE — Removes dangling + unused tagged images{RESET}',
            'cmd_str': 'docker image prune -a -f',
            'info': 'Deletes every local image not currently referenced by a running or stopped container. If needed later, Docker simply re-pulls it.',
            'impact': 'Zero downtime for running or stopped containers; unreferenced tags will need a re-pull if reused.',
            'steps': [{'kind': 'prune', 'label': 'docker image prune -a', 'note': 'removing all unused images',
                       'cmd': ['docker', 'image', 'prune', '-a', '-f']}],
            'refresh_ids': [],
        }
    if act_key == 'prune_build_cache':
        return {
            'title': f'Prune Unused Build Cache (~{bc_s})',
            'risk': f'{GREEN}■ SAFE — Clears unused Docker buildx/build cache{RESET}',
            'cmd_str': 'docker builder prune -f',
            'info': 'Removes unused local image build cache layers. Does not touch images, containers, or volumes.',
            'impact': 'Zero downtime. Subsequent local image builds may be slightly slower once.',
            'steps': [{'kind': 'prune', 'label': 'docker builder prune', 'note': 'clearing unused build cache',
                       'cmd': ['docker', 'builder', 'prune', '-f']}],
            'refresh_ids': [],
        }
    if act_key == 'prune_safe_all':
        return {
            'title': 'Safe Cleanup (Dangling Images + Build Cache)',
            'risk': f'{GREEN}■ SAFE — Removes untagged <none> images and unused build cache{RESET}',
            'cmd_str': 'docker image prune -f && docker builder prune -f',
            'info': 'Runs both safe cleanup passes without touching any tagged images, stopped containers, or volumes.',
            'impact': 'Zero downtime. Fully reversible and safe for routine maintenance.',
            'steps': [
                {'kind': 'prune', 'label': 'docker image prune', 'note': 'removing dangling images',
                 'cmd': ['docker', 'image', 'prune', '-f']},
                {'kind': 'prune', 'label': 'docker builder prune', 'note': 'clearing build cache',
                 'cmd': ['docker', 'builder', 'prune', '-f']},
            ],
            'refresh_ids': [],
        }
    if act_key == 'prune_volumes':
        return {
            'title': f'Prune Unused Local Volumes ({vol_n} unattached · ~{vol_s})',
            'risk': f'{RED}■ CAUTION — Permanently deletes unattached local volumes!{RESET}',
            'cmd_str': 'docker volume prune -f',
            'info': 'Deletes anonymous/unattached local volumes not referenced by ANY running or stopped container. Data inside pruned volumes cannot be recovered.',
            'impact': f'Permanently deletes {vol_n} unattached volume(s) (~{vol_s}). Verify no needed data sits in orphaned volumes first.',
            'steps': [{'kind': 'prune', 'label': 'docker volume prune', 'note': 'removing unattached volumes',
                       'cmd': ['docker', 'volume', 'prune', '-f']}],
            'refresh_ids': [],
        }
    return {}


def build_action_steps_and_meta(act_key: str, target_obj) -> dict:
    """
    Input:
      - Parameters:
          * act_key (str): Action identifier:
              - Single service: 'pull', 'pull_up', 'restart'
              - Stack folder: 'stack_pull', 'stack_update'
              - Global batch: 'update_all_smart', 'update_all_pull'
          * target_obj (dict | list[dict]): Service telemetry dict (single
            service), stack aggregate dict (stack action), or list of outdated
            service dicts (batch update).
      - External Sources:
          * Module theme globals: GREEN, YELLOW, RESET.

    Objective:
      Translate a user-selected action into a Level 2 confirmation checkpoint
      descriptor and an ordered, dependency-linked list of streaming execution
      steps.
      Processing rules:
        1. For single services, emit 'docker pull' / 'docker compose pull',
           optional dependent 'docker compose up -d', or 'docker restart' for
           standalone containers without a Compose file.
        2. For stack actions, skip '@sha256:' pinned images, deduplicate shared
           images, and in 'stack_update' recreate only currently running
           services.
        3. For batch Update All, deduplicate pulls across services sharing an
           image, sum estimated compressed download bytes, link each Compose
           'up -d' step via depends_on='pull:<image>' so failed pulls skip
           recreation, and leave stopped/standalone containers untouched.

    Output:
      - Return (dict): Checkpoint metadata with keys title, risk, cmd_str,
        info, impact, steps (list[dict]), refresh_ids (list[str]), and
        total_est_bytes (int, batch actions only), or {} for unknown act_key.
      - Side Effects: None (pure function).

    Example Output:
      {
          'title': 'Update All Outdated Services (2 services · 1 pulls)',
          'risk': '\\033[38;5;221m■ BATCH UPDATE — 1 running pull+recreate · 1 stopped pull only\\033[0m',
          'cmd_str': 'Pull 1 unique image(s) -> recreate 1 running (skip recreate if pull fails)',
          'steps': [{'kind': 'pull', 'key': 'pull:nextcloud:35', ...}, {'kind': 'compose', 'depends_on': 'pull:nextcloud:35', ...}],
          'refresh_ids': ['nextcloud/nextcloud', 'nextcloud/cron'],
          'total_est_bytes': 492600000,
      }
    """
    # ------------------------------------------------------------------
    # Step 1: Single-service actions (pull, pull_up, restart / standalone)
    # ------------------------------------------------------------------
    if act_key in ('pull', 'pull_up', 'restart'):
        r = target_obj
        cf, svc, img = r['compose_file'], r['service'], r['image']
        est_sz = r.get('upstream', {}).get('compressed_size', 0)
        sz_note = f'~{fmt_bytes_precise(est_sz)}' if est_sz else 'pulling image'
        pull_key = f'pull:{img}'

        if act_key == 'pull':
            pull_cmd = ['docker', 'compose', '--progress', 'plain', '-f', cf, 'pull', svc] if cf else ['docker', 'pull', img]
            return {
                'title': f'Pull Upstream Image for {r["id"]}',
                'risk': f'{GREEN}■ SAFE — Downloads image layers only; running container is NOT touched{RESET}',
                'cmd_str': f'docker pull {img}  (via Docker Engine live byte stream)',
                'info': f'Downloads latest layers for {img} ({sz_note}) with live MB/s & byte progress without restarting {svc}.',
                'impact': 'Zero downtime. Running container stays on previous image until recreated.',
                'steps': [{'kind': 'pull', 'key': pull_key, 'label': service_label(r), 'note': sz_note, 'image': img, 'compose_file': cf,
                           'cmd': pull_cmd}],
                'refresh_ids': [r['id']],
            }
        if act_key == 'pull_up':
            return {
                'title': f'Pull & Recreate {r["id"]}',
                'risk': f'{YELLOW}■ SERVICE RESTART — Brief interruption while container recreates{RESET}',
                'cmd_str': f'docker pull {img} && docker compose -f {cf} up -d {svc}',
                'info': f'Pulls {img} ({sz_note}) and recreates {svc} in-place preserving all mounted volumes and config.',
                'impact': f'Service {svc} restarts (~2-15s interruption).',
                'steps': [
                    {'kind': 'pull', 'key': pull_key, 'label': f'{service_label(r)} (pull)', 'note': sz_note, 'image': img, 'compose_file': cf,
                     'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'pull', svc]},
                    {'kind': 'compose', 'depends_on': pull_key, 'label': f'{service_label(r)} (up -d)', 'note': 'recreating container', 'image': img, 'compose_file': cf,
                     'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'up', '-d', svc]},
                ],
                'refresh_ids': [r['id']],
            }
        if not cf:
            cname = r.get('container_name') or svc
            return {
                'title': f'Restart Standalone Container {cname}',
                'risk': f'{YELLOW}■ CONTAINER RESTART — Brief interruption while container restarts{RESET}',
                'cmd_str': f'docker restart {cname}',
                'info': f'Restarts standalone container {cname} in-place (note: recreating with a newly pulled image requires re-running its original docker run command).',
                'impact': f'Container {cname} restarts (~2-10s).',
                'steps': [{'kind': 'compose', 'label': service_label(r), 'note': 'restarting container', 'image': img, 'compose_file': '',
                           'cmd': ['docker', 'restart', cname]}],
                'refresh_ids': [r['id']],
            }
        return {
            'title': f'Recreate / Restart {r["id"]}',
            'risk': f'{YELLOW}■ SERVICE RESTART — Brief interruption while container restarts{RESET}',
            'cmd_str': f'docker compose -f {cf} up -d --force-recreate {svc}',
            'info': f'Recreates and starts {svc} using the local image.',
            'impact': f'Service {svc} restarts (~2-10s).',
            'steps': [{'kind': 'compose', 'label': service_label(r), 'note': 'recreating container', 'image': img, 'compose_file': cf,
                       'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'up', '-d', '--force-recreate', svc]}],
            'refresh_ids': [r['id']],
        }

    # ------------------------------------------------------------------
    # Step 2: Stack folder actions (deduplicated pulls + running up -d)
    # ------------------------------------------------------------------
    if act_key in ('stack_pull', 'stack_update'):
        agg = target_obj
        cf = agg['compose_file']
        svcs = agg['services']
        running_svcs = [s for s in svcs if s.get('state_code') == 'up']
        steps = []
        seen_pull_imgs = set()
        for s in svcs:
            img = s['image']
            if '@sha256:' in img or img in seen_pull_imgs:
                continue
            seen_pull_imgs.add(img)
            est = s.get('upstream', {}).get('compressed_size', 0)
            steps.append({
                'kind': 'pull', 'key': f'pull:{img}', 'label': f'{service_label(s)} (pull)',
                'note': f'~{fmt_bytes_precise(est)}' if est else 'pulling image',
                'image': img, 'compose_file': cf,
                'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'pull', s['service']] if cf else ['docker', 'pull', img],
            })

        if act_key == 'stack_pull':
            return {
                'title': f'Pull All Images in Stack {agg["stack"]}/',
                'risk': f'{GREEN}■ SAFE — Downloads images only; no containers restarted{RESET}',
                'cmd_str': f'docker pull ({len(steps)} unique unpinned images in {agg["stack"]}/)',
                'info': f'Pulls latest images for {agg["stack"]}/ with live download speed & size tracking. Pinned @sha256 images are skipped.',
                'impact': 'Zero downtime.',
                'steps': steps,
                'refresh_ids': [s['id'] for s in svcs],
            }
        for s in running_svcs:
            steps.append({
                'kind': 'compose', 'depends_on': f'pull:{s["image"]}',
                'label': f'{service_label(s)} (up -d)', 'note': 'recreating running',
                'image': s['image'], 'compose_file': cf,
                'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'up', '-d', s['service']],
            })
        return {
            'title': f'Smart Update Stack {agg["stack"]}/',
            'risk': f'{YELLOW}■ STACK UPDATE — Recreates running services only ({len(running_svcs)}/{len(svcs)} UP){RESET}',
            'cmd_str': f'Pull {len(seen_pull_imgs)} unique image(s) -> recreate {len(running_svcs)} running service(s)',
            'info': f'Pulls images in {agg["stack"]}/ with live MB/s tracking, then recreates ONLY services currently UP. Stopped services stay stopped.',
            'impact': f'{len(running_svcs)} running service(s) briefly restart; {len(svcs) - len(running_svcs)} stopped stay stopped.',
            'steps': steps,
            'refresh_ids': [s['id'] for s in svcs],
        }

    # ------------------------------------------------------------------
    # Step 3: Global Update All batch actions (deduplicated & safe)
    # ------------------------------------------------------------------
    if act_key in ('update_all_smart', 'update_all_pull'):
        outdated = target_obj
        steps = []
        running_cnt = 0
        stopped_cnt = 0
        pulled_imgs = set()
        total_est_bytes = 0

        for r in outdated:
            cf, svc, img = r['compose_file'], r['service'], r['image']
            is_up = (r.get('state_code') == 'up')
            can_recreate = bool(is_up and cf)
            if can_recreate: running_cnt += 1
            else:            stopped_cnt += 1

            pull_key = f'pull:{img}'
            if r['status_code'] == 'update' and img not in pulled_imgs:
                pulled_imgs.add(img)
                est = r.get('upstream', {}).get('compressed_size', 0)
                total_est_bytes += est
                steps.append({
                    'kind': 'pull', 'key': pull_key,
                    'label': f'{service_label(r)} (pull)',
                    'note': f'~{fmt_bytes_precise(est)}' if est else 'pulling update',
                    'image': img, 'compose_file': cf,
                    'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'pull', svc] if cf else ['docker', 'pull', img],
                })
            if act_key == 'update_all_smart' and can_recreate:
                steps.append({
                    'kind': 'compose', 'depends_on': pull_key if r['status_code'] == 'update' else None,
                    'label': f'{service_label(r)} (up -d)',
                    'note': 'recreating running container',
                    'image': img, 'compose_file': cf,
                    'cmd': ['docker', 'compose', '--progress', 'plain', '-f', cf, 'up', '-d', svc],
                })

        est_str = f' · Est. download: ~{fmt_bytes_precise(total_est_bytes)}' if total_est_bytes > 0 else ''
        if act_key == 'update_all_pull':
            return {
                'title': f'Pull All Outdated Images ({len(pulled_imgs)} unique)',
                'risk': f'{GREEN}■ SAFE — Downloads updates only; zero container restarts{est_str}{RESET}',
                'cmd_str': f'Pull {len(pulled_imgs)} unique outdated image(s) with live byte/speed progress',
                'info': 'Downloads newer images for all outdated services (shared images are pulled once). Running containers remain untouched until recreated.',
                'impact': 'Zero downtime across all stacks.',
                'steps': steps,
                'refresh_ids': [r['id'] for r in outdated],
                'total_est_bytes': total_est_bytes,
            }
        return {
            'title': f'Update All Outdated Services ({len(outdated)} services · {len(pulled_imgs)} pulls)',
            'risk': f'{YELLOW}■ BATCH UPDATE — {running_cnt} running pull+recreate · {stopped_cnt} stopped pull only{est_str}{RESET}',
            'cmd_str': f'Pull {len(pulled_imgs)} unique image(s) -> recreate {running_cnt} running (skip recreate if pull fails)',
            'info': (
                'Updates every outdated service with live MB/s download speed & byte progress. '
                'Shared images (e.g. nextcloud + cron) are pulled once. Running containers recreate in-place; stopped containers stay stopped.'
            ),
            'impact': f'{running_cnt} running service(s) briefly restart; {stopped_cnt} stopped remain stopped.',
            'steps': steps,
            'refresh_ids': [r['id'] for r in outdated],
            'total_est_bytes': total_est_bytes,
        }
    return {}


def get_container_logs(r: dict, tail: int = 20) -> list:
    """
    Input:
      - Parameters:
          * r (dict): Service telemetry dict with optional 'container' subdict.
          * tail (int): Maximum number of trailing non-empty log lines to
            return (default 20).
      - External Sources:
          * Subprocess: ['docker', 'logs', '--tail', str(tail), <name>]
            (10s timeout).

    Objective:
      Retrieve the last N non-empty stdout/stderr log lines for a service's
      container to display inline in Level 1 Deep-Dive. Fails open with an
      explanatory placeholder line if no container exists, logs are empty, or
      'docker logs' errors/times out.

    Output:
      - Return (list[str]): Up to tail stripped log lines, or a 1-element
        status placeholder list.
      - Side Effects: Spawns read-only 'docker logs' subprocess (shell=False).

    Example Output:
      ['2026-12-19T12:00:01Z INFO server listening on :8080']
      ['(No container exists for this service)']
    """
    c = r.get('container')
    if not c or not c.get('name'):
        return ['(No container exists for this service)']
    try:
        p = subprocess.run(['docker', 'logs', '--tail', str(tail), c['name']], capture_output=True, text=True, timeout=10)
        combined = (p.stdout or '') + (p.stderr or '')
        lines = [ln.rstrip() for ln in combined.splitlines() if ln.strip()]
        return lines[-tail:] if lines else ['(No log output)']
    except Exception as e:
        # Fail-open: return inline diagnostic text instead of crashing the
        # interactive TUI when docker logs times out or the container vanished.
        return [f'(Could not read logs: {e})']


################################################################################
# Layout & Rendering (1080p-friendly, <= 108 cols total, pixel-perfect alignment)
################################################################################

def status_badge(r: dict) -> str:
    """
    Input:
      - Parameters:
          * r (dict): Service telemetry record containing 'status_code' (and
            'status_text' for error fallback).
      - External Sources:
          * Module theme globals: GREEN, YELLOW, CYAN, BLUE, GRAY, RED, BOLD,
            RESET.

    Objective:
      Format a service's version verdict into a fixed-width, single-cell-glyph
      ANSI badge ('■ CURRENT', '■ UPDATE', '■ RESTART', '■ PINNED',
      '○ MISSING', or red '■ <status_text[:8]>').

    Output:
      - Return (str): ANSI-styled status badge string (<= 10 visible cells).
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;150m■ CURRENT\\033[0m'
      '\\033[38;5;221m\\033[1m■ UPDATE\\033[0m'
    """
    sc = r['status_code']
    if sc == 'current':    return f'{GREEN}■ CURRENT{RESET}'
    if sc == 'update':     return f'{YELLOW}{BOLD}■ UPDATE{RESET}'
    if sc == 'restart':    return f'{CYAN}{BOLD}■ RESTART{RESET}'
    if sc == 'pinned':     return f'{BLUE}■ PINNED{RESET}'
    if sc == 'not_pulled': return f'{GRAY}○ MISSING{RESET}'
    return f'{RED}■ {r["status_text"][:8]}{RESET}'


def state_badge(r: dict) -> str:
    """
    Input:
      - Parameters:
          * r (dict): Service telemetry record containing optional 'state_code'
            ('up', 'down', 'none') and 'state_text'.
      - External Sources:
          * Module theme globals: GREEN, GRAY, DARK_GRAY, RESET.

    Objective:
      Format a service's live container runtime state into a compact single-cell
      ANSI badge ('● UP', '○ <state_text[:6]>', or '· NONE').

    Output:
      - Return (str): ANSI-styled container state badge string (<= 8 visible cells).
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;150m● UP\\033[0m'
      '\\033[38;5;238m· NONE\\033[0m'
    """
    st = r.get('state_code', 'none')
    if st == 'up':   return f'{GREEN}● UP{RESET}'
    if st == 'down': return f'{GRAY}○ {r["state_text"][:6]}{RESET}'
    return f'{DARK_GRAY}· NONE{RESET}'


def compute_layout(term_cols: int) -> dict:
    """
    Input:
      - Parameters:
          * term_cols (int): Current terminal width in columns.
      - External Sources: None.

    Objective:
      Compute the 5-column overview table geometry dynamically across the full
      terminal width (floor 84 cols, zero hardcoded upper cap, symmetric 2-col
      margins) so every view renders with zero line-wrapping or border drift
      across narrow, standard, and ultrawide viewports.

    Output:
      - Return (dict): Layout specification with keys:
          * headers (list[str]): ['SERVICE', 'STATE', 'LOCAL', 'UPSTREAM', 'STATUS'].
          * aligns (list[str]): Five 'left' alignment specifiers.
          * widths (list[int]): Five column cell widths [w_svc, 8, w_loc, w_up, 10].
          * inner_w (int): Exact inner box width between left/right '│' borders.
      - Side Effects: None (pure function).

    Example Output:
      {
          'headers': ['SERVICE', 'STATE', 'LOCAL', 'UPSTREAM', 'STATUS'],
          'aligns': ['left', 'left', 'left', 'left', 'left'],
          'widths': [24, 8, 24, 24, 10],
          'inner_w': 104,
      }
    """
    target_outer = max(84, term_cols - 4)
    inner_w = target_outer - 2
    avail = inner_w - 14
    w_state  = 8
    w_status = 10
    rem = max(52, avail - w_state - w_status)
    w_svc = max(20, int(rem * 0.30))
    rem2 = rem - w_svc
    w_loc = rem2 // 2
    w_up  = rem2 - w_loc

    widths = [w_svc, w_state, w_loc, w_up, w_status]
    actual_inner = sum(widths) + 2 * len(widths) + (len(widths) - 1)
    return {
        'headers': ['SERVICE', 'STATE', 'LOCAL', 'UPSTREAM', 'STATUS'],
        'aligns':  ['left', 'left', 'left', 'left', 'left'],
        'widths':  widths,
        'inner_w': actual_inner,
    }


def summary_counts(services: list) -> dict:
    """
    Input:
      - Parameters:
          * services (list[dict]): List of checked service records, each with a
            'status_code' key.
      - External Sources: None.

    Objective:
      Count services per status_code category ('current', 'update', 'restart',
      'pinned', 'not_pulled', 'error') for the Level 0 Overview banner.

    Output:
      - Return (dict[str, int]): Counts keyed by status_code (always seeded
        with all 6 standard categories initialized to 0).
      - Side Effects: None (pure function).

    Example Output:
      {'current': 10, 'update': 2, 'restart': 0, 'pinned': 1, 'not_pulled': 0, 'error': 0}
    """
    counts = {'current': 0, 'update': 0, 'restart': 0, 'pinned': 0, 'not_pulled': 0, 'error': 0}
    for r in services:
        counts[r['status_code']] = counts.get(r['status_code'], 0) + 1
    return counts


def render_overview_card(
    telemetry: dict,
    layout: dict,
    updates_only: bool = False,
    collapsed_stacks: set = None,
    cursor_idx: int = 0,
    interactive: bool = False,
    indent: str = '  ',
):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full scan telemetry dict from collect_all().
          * layout (dict): Table geometry from compute_layout().
          * updates_only (bool): Filter grid to update/restart/error rows
            (default False).
          * collapsed_stacks (set[str] | None): Folded stack folder names.
          * cursor_idx (int): Active selection index in interactive mode.
          * interactive (bool): True for TUI mode (selection cursor, anchored
            [a] Update All and [c] Storage & Cleanup bars, 2-row preview strip,
            animated ncrush marker); False for static CLI table + footers.
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals: GREEN, YELLOW, CYAN, BLUE, GRAY, DARK_GRAY,
            RED, WHITE, BG_SEL, BOLD, RESET.

    Objective:
      Render the complete Level 0 Overview rounded-box card with exact outer
      alignment on every row.
      Processing rules:
        1. Build the top status banner and 5-column table header.
        2. Render collapsible multi-service folder rows and flat/tree service
           rows, tracking sel_line_idx for viewport scrolling.
        3. In interactive mode, append anchored [a] Update All and [c] Storage
           & Cleanup bars plus a 2-row contextual preview strip for the
           selected row and an animated bottom-right ncrush marker.
        4. In static mode, append an Updates Available summary list and compact
           Docker storage hygiene footer plus a static dim ncrush marker.

    Output:
      - Return (tuple[list[str], int, list[tuple]]):
          * lines: Exact-width rendered ANSI box lines.
          * sel_line_idx: 0-based index of the currently selected line in lines.
          * entries: Full ordered entry list returned by build_overview_entries().
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ DOCKER — ... │', ...], 5, [('service', {...}, {'tree': None}), ...])
    """
    # ------------------------------------------------------------------
    # Step 1: Compute counts, entries, banner, and 5-column table header
    # ------------------------------------------------------------------
    if collapsed_stacks is None:
        collapsed_stacks = set()

    all_svcs = telemetry['services']
    counts = summary_counts(all_svcs)
    entries = build_overview_entries(telemetry, updates_only, collapsed_stacks, interactive)

    widths = layout['widths']
    aligns = layout['aligns']
    inner_w = layout['inner_w']
    lines = []
    sel_line_idx = 0
    selected_entry = None

    parts = [f'{GREEN}{counts["current"]} current{RESET}']
    if counts['update']:
        parts.append(f'{YELLOW}{BOLD}{counts["update"]} update{"s" if counts["update"] != 1 else ""}{RESET}')
    else:
        parts.append(f'{GRAY}0 updates{RESET}')
    if counts['restart']:
        parts.append(f'{CYAN}{counts["restart"]} restart{RESET}')
    if counts['pinned']:
        parts.append(f'{BLUE}{counts["pinned"]} pinned{RESET}')
    if counts['not_pulled']:
        parts.append(f'{GRAY}{counts["not_pulled"]} missing{RESET}')
    if counts['error']:
        parts.append(f'{RED}{counts["error"]} error{"s" if counts["error"] != 1 else ""}{RESET}')

    filt_tag = f'  {YELLOW}[UPDATES ONLY]{RESET}' if updates_only else ''
    root_disp = telemetry.get('root_label') or telemetry.get('root_dir') or 'host-wide'
    banner = (
        f'{BOLD}{WHITE}DOCKER{RESET} {GRAY}— {root_disp} · '
        f'{len(all_svcs)} services · ' + f' {DARK_GRAY}·{RESET} '.join(parts) + filt_tag
    )

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(banner, inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], widths, '├', '┤', '─', DARK_GRAY, indent))
    hdr_cells = [f'{BOLD}{WHITE}{h}{RESET}' for h in layout['headers']]
    lines.append(render_grid_row(hdr_cells, widths, aligns, DARK_GRAY, indent))
    lines.append(render_junction_line(widths, widths, '├', '┤', '─', DARK_GRAY, indent))

    # ------------------------------------------------------------------
    # Step 2: Render stack folders and service rows in the main grid
    # ------------------------------------------------------------------
    grid_entries = [e for e in entries if e[0] not in ('update_all', 'hygiene')]
    update_all_entry = next((e for e in entries if e[0] == 'update_all'), None)
    hygiene_entry = next((e for e in entries if e[0] == 'hygiene'), None)
    hyg = telemetry.get('hygiene') or {'ok': False}

    if not grid_entries:
        lines.append(render_full_span_row(f'{GREEN}■ All services are up to date!{RESET}', inner_w, DARK_GRAY, indent))
    else:
        for e_idx, (etype, eobj, emeta) in enumerate(grid_entries):
            is_sel = (interactive and e_idx == cursor_idx)
            if is_sel:
                sel_line_idx = len(lines)
                selected_entry = (etype, eobj, emeta)

            ptr = f'{CYAN}{BOLD}❯{RESET} ' if is_sel else ('  ' if interactive else '')

            if etype == 'folder':
                agg = eobj
                arrow = '▸' if emeta['collapsed'] else '▾'
                n_ch = len(agg['services'])
                fld_cell = f'{ptr}{CYAN}{BOLD}{arrow} {agg["stack"]}/{RESET} {GRAY}({n_ch}){RESET}'
                row_cells = [
                    fld_cell,
                    agg['state_badge'],
                    f'{GRAY}{agg["summary_text"]}{RESET}',
                    f'{DARK_GRAY}{"collapsed" if emeta["collapsed"] else "stack folder"}{RESET}',
                    agg['status_badge'],
                ]
                lines.append(render_grid_row(row_cells, widths, aligns, DARK_GRAY, indent, selected=is_sel))
            else:
                r = eobj
                tree = emeta.get('tree')
                if tree == 'mid':
                    lbl = f'{DARK_GRAY}├─{RESET} {WHITE}{BOLD if is_sel else ""}{short_child_name(r["stack"], r["service"])}{RESET}'
                elif tree == 'last':
                    lbl = f'{DARK_GRAY}└─{RESET} {WHITE}{BOLD if is_sel else ""}{short_child_name(r["stack"], r["service"])}{RESET}'
                else:
                    lbl = f'{WHITE}{BOLD if is_sel else ""}{service_label(r)}{RESET}'
                svc_cell = f'{ptr}{lbl}'

                sc = r['status_code']
                loc_col = WHITE if r.get('local', {}).get('present') else GRAY
                up_col = YELLOW if sc == 'update' else (CYAN if sc == 'restart' else (BLUE if sc == 'pinned' else (RED if sc == 'error' else GRAY)))

                row_cells = [
                    svc_cell,
                    state_badge(r),
                    f'{loc_col}{r["local_short"]}{RESET}',
                    f'{up_col}{r["upstream_short"]}{RESET}',
                    status_badge(r),
                ]
                lines.append(render_grid_row(row_cells, widths, aligns, DARK_GRAY, indent, selected=is_sel))

    # ------------------------------------------------------------------
    # Step 3: Render interactive action bars + preview OR static footers
    # ------------------------------------------------------------------
    if interactive:
        lines.append(render_junction_line(widths if grid_entries else [inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

        ua_idx = len(grid_entries)
        is_ua_sel = (cursor_idx == ua_idx)
        outdated = update_all_entry[1] if update_all_entry else []
        if is_ua_sel:
            sel_line_idx = len(lines)
            selected_entry = update_all_entry

        if outdated:
            run_c = sum(1 for r in outdated if r.get('state_code') == 'up')
            stp_c = len(outdated) - run_c
            ua_ptr = f'{CYAN}{BOLD}❯{RESET} ' if is_ua_sel else '  '
            ua_hint = f'  {CYAN}[Enter: Run · p: Pull Only]{RESET}' if is_ua_sel else ''
            ua_line = (
                f'{ua_ptr}{YELLOW}{BOLD}[a] Update All Outdated ({len(outdated)}){RESET}  '
                f'{GRAY}({run_c} up · {stp_c} stopped){RESET}{ua_hint}'
            )
            lines.append(render_full_span_row(ua_line, inner_w, DARK_GRAY, indent, bg=(BG_SEL if is_ua_sel else '')))
        else:
            ua_ptr = f'{CYAN}{BOLD}❯{RESET} ' if is_ua_sel else '  '
            ua_line = f'{ua_ptr}{GREEN}[a] Update All{RESET}  {GRAY}— All containers are already up to date!{RESET}'
            lines.append(render_full_span_row(ua_line, inner_w, DARK_GRAY, indent, bg=(BG_SEL if is_ua_sel else '')))

        # Second anchored action bar: Docker Storage & Stale Cleanup
        hyg_idx = len(grid_entries) + 1
        is_hyg_sel = (cursor_idx == hyg_idx)
        if is_hyg_sel:
            sel_line_idx = len(lines)
            selected_entry = hygiene_entry

        hyg_ptr = f'{CYAN}{BOLD}❯{RESET} ' if is_hyg_sel else '  '
        if hyg.get('ok'):
            tot_s = fmt_bytes_precise(hyg['total_disk_bytes'])
            rec_b = hyg['total_reclaimable_bytes']
            rec_s = fmt_bytes_precise(rec_b)
            dang_n = len(hyg.get('dangling_images') or [])
            unus_n = len(hyg.get('unused_images') or [])
            warn_col = YELLOW if (rec_b >= 500_000_000 or dang_n > 0) else GREEN
            hyg_hint = f'  {CYAN}[Enter: Inspect & Clean]{RESET}' if is_hyg_sel else ''
            hyg_line = (
                f'{hyg_ptr}{warn_col}{BOLD}[c] Storage & Cleanup{RESET}  '
                f'{GRAY}{tot_s} disk · {RESET}{warn_col}{rec_s} reclaimable{RESET}'
                f'{GRAY} ({dang_n} dangling · {unus_n} unused imgs){RESET}{hyg_hint}'
            )
        else:
            hyg_line = f'{hyg_ptr}{GRAY}[c] Storage & Cleanup  — docker df unavailable{RESET}'
        lines.append(render_full_span_row(hyg_line, inner_w, DARK_GRAY, indent, bg=(BG_SEL if is_hyg_sel else '')))

        # 2-row context preview strip
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        if selected_entry is not None:
            etype, eobj, emeta = selected_entry
            if etype == 'service':
                r = eobj
                loc_dt = r.get('local', {}).get('created') or '-'
                up_dt  = r.get('upstream', {}).get('created') or '-'
                dt_str = f'{loc_dt} -> {up_dt}' if loc_dt != up_dt else loc_dt
                sz_str = fmt_size(r.get('local', {}).get('size', 0))
                try:
                    rel_cf = str(Path(r['compose_file']).relative_to(telemetry['root_dir']))
                except ValueError:
                    rel_cf = os.path.basename(r['compose_file'])
                lines.append(render_full_span_row(
                    f'{GRAY}Image:{RESET} {WHITE}{r["image"]}{RESET}   {GRAY}File:{RESET} {GRAY}{rel_cf}{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
                lines.append(render_full_span_row(
                    f'{GRAY}Built:{RESET} {CYAN}{dt_str}{RESET}   {GRAY}Size:{RESET} {WHITE}{sz_str}{RESET}   '
                    f'{CYAN}[Enter: Details & Actions]{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
            elif etype == 'folder':
                agg = eobj
                try:
                    rel_cf = str(Path(agg['compose_file']).relative_to(telemetry['root_dir']))
                except ValueError:
                    rel_cf = os.path.basename(agg['compose_file'])
                sv_names = ', '.join(short_child_name(agg['stack'], s['service']) for s in agg['services'])
                lines.append(render_full_span_row(
                    f'{GRAY}Stack:{RESET} {CYAN}{agg["stack"]}/{RESET} ({len(agg["services"])} services: {WHITE}{sv_names}{RESET})',
                    inner_w, DARK_GRAY, indent
                ))
                lines.append(render_full_span_row(
                    f'{GRAY}File:{RESET}  {GRAY}{rel_cf}{RESET}   '
                    f'{CYAN}[Space/←/→: Fold/Expand · Enter: Stack Actions]{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
            elif etype == 'update_all':
                names = ', '.join(service_label(r) for r in eobj[:6]) + (f' +{len(eobj) - 6} more' if len(eobj) > 6 else '')
                lines.append(render_full_span_row(
                    f'{GRAY}Targets:{RESET} {YELLOW}{names if eobj else "none"}{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
                lines.append(render_full_span_row(
                    f'{GRAY}Mode:{RESET}    {WHITE}Smart Update{RESET} (recreates running only; stopped stay stopped)   '
                    f'{CYAN}[Enter: Checkpoint]{RESET}',
                    inner_w, DARK_GRAY, indent
                ))
            elif etype == 'hygiene':
                if hyg.get('ok'):
                    im_s = fmt_bytes_precise(hyg['images_size'])
                    im_r = fmt_bytes_precise(hyg['images_reclaimable'])
                    vl_s = fmt_bytes_precise(hyg['volumes_size'])
                    bc_s = fmt_bytes_precise(hyg['build_cache_size'])
                    lines.append(render_full_span_row(
                        f'{GRAY}Usage:{RESET}  {WHITE}Images {im_s}{RESET} {GRAY}({im_r} rec){RESET} · '
                        f'{WHITE}Vols {vl_s}{RESET} {GRAY}({hyg["volumes_unused"]} unused){RESET} · '
                        f'{WHITE}Cache {bc_s}{RESET}',
                        inner_w, DARK_GRAY, indent
                    ))
                    lines.append(render_full_span_row(
                        f'{GRAY}Stale:{RESET}  {YELLOW}{len(hyg["dangling_images"])} dangling{RESET} · '
                        f'{WHITE}{len(hyg["unused_images"])} unused tagged{RESET} · '
                        f'{GRAY}{hyg["containers_stopped"]} stopped ctrs{RESET}   '
                        f'{CYAN}[Enter: Cleanup Menu]{RESET}',
                        inner_w, DARK_GRAY, indent
                    ))
                else:
                    lines.append(render_full_span_row(
                        f'{GRAY}Status:{RESET} {RED}{hyg.get("error", "Docker socket unavailable")}{RESET}',
                        inner_w, DARK_GRAY, indent
                    ))
                    lines.append(render_full_span_row(
                        f'{GRAY}Tip:{RESET}    Ensure your user can access /var/run/docker.sock',
                        inner_w, DARK_GRAY, indent
                    ))
        lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    else:
        # Static mode: clean update summary + compact storage hygiene footer
        updates = [r for r in all_svcs if r['status_code'] in ('update', 'restart')]
        has_footer = bool(updates or hyg.get('ok'))
        if has_footer:
            lines.append(render_junction_line(widths if grid_entries else [inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        if updates:
            lines.append(render_full_span_row(
                f'{BOLD}{YELLOW}Updates Available ({len(updates)}){RESET} '
                f'{GRAY}— run interactively (without -s) for Update All & live pull progress{RESET}',
                inner_w, DARK_GRAY, indent
            ))
            for u in updates:
                ld = u.get('local', {}).get('created') or '-'
                ud = u.get('upstream', {}).get('created') or '-'
                lines.append(render_full_span_row(
                    f'  {WHITE}{service_label(u):<22}{RESET} {GRAY}{u["image"]}{RESET}  {DARK_GRAY}({ld} -> {ud}){RESET}',
                    inner_w, DARK_GRAY, indent
                ))
            if hyg.get('ok'):
                lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        if hyg.get('ok'):
            tot_s = fmt_bytes_precise(hyg['total_disk_bytes'])
            rec_b = hyg['total_reclaimable_bytes']
            rec_s = fmt_bytes_precise(rec_b)
            im_s  = fmt_bytes_precise(hyg['images_size'])
            vl_s  = fmt_bytes_precise(hyg['volumes_size'])
            bc_s  = fmt_bytes_precise(hyg['build_cache_size'])
            dang_n = len(hyg.get('dangling_images') or [])
            unus_n = len(hyg.get('unused_images') or [])
            rec_col = YELLOW if (rec_b >= 500_000_000 or dang_n > 0) else GREEN
            lines.append(render_full_span_row(
                f'{BOLD}{WHITE}Storage:{RESET} {WHITE}{tot_s}{RESET} '
                f'{GRAY}({im_s} img · {vl_s} vol · {bc_s} cache){RESET} '
                f'{DARK_GRAY}│{RESET} {rec_col}{BOLD}{rec_s} rec{RESET} '
                f'{GRAY}({dang_n} dang · {unus_n} unused){RESET}',
                inner_w, DARK_GRAY, indent
            ))
        lines.append(render_junction_line([inner_w - 2] if has_footer else (widths if grid_entries else [inner_w - 2]), [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=False))

    return lines, sel_line_idx, entries


def render_checkpoint_block(meta: dict, inner_w: int, checkpoint_btn: int, show_action_info: bool, indent: str = '  ', extra_lines: list = None):
    """
    Input:
      - Parameters:
          * meta (dict): Action checkpoint metadata from
            build_action_steps_and_meta() or build_hygiene_action_meta() with
            keys title, risk, cmd_str, info, impact.
          * inner_w (int): Exact inner box width.
          * checkpoint_btn (int): Focused button index (0=Yes, 1=No, 2=Info).
          * show_action_info (bool): If True, render wrapped explanation and
            impact rows above the button bar.
          * indent (str): Leading indentation spaces (default '  ').
          * extra_lines (list[str] | None): Optional extra detail rows (e.g.
            batch update operations table) inserted before info text.
      - External Sources:
          * Module theme globals: DARK_GRAY, YELLOW, GRAY, WHITE, CYAN, GREEN,
            RED, BG_SEL, BOLD, RESET.

    Objective:
      Render the reusable Level 2 Action Confirmation modal block showing risk
      level, wrapped command preview, optional extra details, toggleable impact
      explanation, the 3 confirmation buttons ([y], [n], [i]), and the closing
      border with an animated ncrush marker.

    Output:
      - Return (tuple[list[str], int]):
          * lines: Boxed ANSI lines ending with the bottom border.
          * sel_offset: Line index offset of the interactive button row inside
            lines.
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ├──...──┤', '  │ Action Checkpoint: ... │', ..., '  ╰──...⬡─╯'], 9)
    """
    lines = []
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(f'{BOLD}{YELLOW}Action Checkpoint: {meta["title"]}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_full_span_row(f'  {meta["risk"]}', inner_w, DARK_GRAY, indent))
    cmd_wrap = textwrap.wrap(meta['cmd_str'], width=max(40, inner_w - 16), break_long_words=False, break_on_hyphens=False)
    for ci, cln in enumerate(cmd_wrap):
        prefix = f'  {GRAY}Command:{RESET} ' if ci == 0 else '           '
        lines.append(render_full_span_row(f'{prefix}{WHITE}{cln}{RESET}', inner_w, DARK_GRAY, indent))

    if extra_lines:
        lines.append(render_full_span_row('', inner_w, DARK_GRAY, indent))
        for ex in extra_lines:
            lines.append(render_full_span_row(ex, inner_w, DARK_GRAY, indent))

    if show_action_info:
        lines.append(render_full_span_row('', inner_w, DARK_GRAY, indent))
        wrap_w = max(40, inner_w - 10)
        for wln in textwrap.wrap(meta['info'], width=wrap_w):
            lines.append(render_full_span_row(f'  {GRAY}{wln}{RESET}', inner_w, DARK_GRAY, indent))
        lines.append(render_full_span_row(f'  {CYAN}Impact:{RESET} {WHITE}{meta["impact"]}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_full_span_row('', inner_w, DARK_GRAY, indent))
    btns = [
        (' Yes, Execute (y) ', GREEN),
        (' No, Cancel (n) ',   RED),
        (' Toggle Info (i) ',  CYAN),
    ]
    btn_parts = []
    for b_i, (b_lbl, b_col) in enumerate(btns):
        if b_i == checkpoint_btn:
            btn_parts.append(f'{BG_SEL}{BOLD}{b_col}[{b_lbl}]{RESET}')
        else:
            btn_parts.append(f'{DARK_GRAY}[{RESET}{GRAY}{b_lbl}{DARK_GRAY}]{RESET}')
    sel_offset = len(lines)
    lines.append(render_full_span_row('  ' + '   '.join(btn_parts), inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_offset


def render_focused_service_view(
    r: dict,
    layout: dict,
    sub_idx: int = 0,
    show_logs: bool = False,
    show_raw: bool = False,
    l2_act: str = None,
    checkpoint_btn: int = 2,
    show_action_info: bool = True,
    status_msg=None,
    indent: str = '  ',
):
    """
    Input:
      - Parameters:
          * r (dict): Checked service telemetry record.
          * layout (dict): Layout specification from compute_layout().
          * sub_idx (int): Highlighted Level 1 action menu index (default 0).
          * show_logs (bool): If True, append the last 20 container log lines
            via get_container_logs() (default False).
          * show_raw (bool): If True, append full local/upstream digests and
            sorted OCI labels (default False).
          * l2_act (str | None): Active Level 2 checkpoint action key, or None.
          * checkpoint_btn (int): Focused Level 2 button (0=Yes, 1=No, 2=Info).
          * show_action_info (bool): Toggle Level 2 detail text (default True).
          * status_msg (tuple[bool, str] | None): Optional (ok, message) banner.
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Subprocess (when show_logs is True): 'docker logs' via
            get_container_logs().
          * Module theme globals: WHITE, DARK_GRAY, GRAY, CYAN, YELLOW, GREEN,
            RED, BG_SEL, BOLD, RESET.

    Objective:
      Render the Level 1 Focused Service Inspector card comparing local vs.
      upstream versions, digests, build dates, sizes, and OCI metadata, plus
      either a Level 2 Action Checkpoint or the interactive action menu with
      optional inline container logs and raw labels.

    Output:
      - Return (tuple[list[str], int]): (lines, sel_line_idx) where lines is
        the list of exact-width ANSI box lines and sel_line_idx is the focused
        row index.
      - Side Effects: None when show_logs is False; spawns read-only 'docker
        logs' subprocess when show_logs is True.

    Example Output:
      (['  ╭──────...──────╮', '  │ nextcloud/nextcloud │ ... │', ..., '  ╰──...⬡─╯'], 14)
    """
    # ------------------------------------------------------------------
    # Step 1: Render service header, container info, and local vs. upstream
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    lines = []
    sel_line_idx = 0

    loc = r.get('local', {})
    up  = r.get('upstream', {})
    ctr = r.get('container')
    labels = up.get('labels') or loc.get('labels') or {}

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}{r["id"]}{RESET}  {DARK_GRAY}│{RESET}  {state_badge(r)}  {DARK_GRAY}│{RESET}  {status_badge(r)}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

    ctr_str = f'{ctr["name"]} ({ctr["status"]}' + (f', {ctr["health"]}' if ctr.get('health') else '') + f', started {ctr["started_at"]})' if ctr else 'no container created'
    cf_disp = r['compose_file'] or '(standalone — docker run)'
    lines.append(render_full_span_row(f'{GRAY}Image:     {RESET}{WHITE}{r["image"]}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_full_span_row(f'{GRAY}Compose:   {RESET}{GRAY}{cf_disp}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_full_span_row(f'{GRAY}Container: {RESET}{WHITE}{ctr_str}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    loc_dig = short_sha(loc['digests'][0] if loc.get('digests') else loc.get('id', ''), 16) or '-'
    up_dig  = short_sha(up.get('top_digest', ''), 16) or '-'
    loc_ver = loc.get('version') or '(no OCI version label)'
    up_ver  = up.get('version') or ('(digest pinned)' if up.get('pinned') else '(digest / push date)')
    loc_dt  = loc.get('created') or '-'
    up_dt   = up.get('created') or '-'
    sz_str  = fmt_size(loc.get('size', 0))

    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}LOCAL   {RESET}  {GRAY}Version:{RESET} {WHITE}{loc_ver}{RESET}   '
        f'{GRAY}Built:{RESET} {WHITE}{loc_dt}{RESET}   {GRAY}Size:{RESET} {WHITE}{sz_str}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(f'          {GRAY}Digest: {RESET} {GRAY}sha256:{loc_dig}{RESET}', inner_w, DARK_GRAY, indent))
    up_col = YELLOW if r['status_code'] == 'update' else (GREEN if r['status_code'] == 'current' else CYAN)
    lines.append(render_full_span_row(
        f'{BOLD}{up_col}UPSTREAM{RESET}  {GRAY}Version:{RESET} {up_col}{up_ver}{RESET}   {GRAY}Built:{RESET} {up_col}{up_dt}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(f'          {GRAY}Digest: {RESET} {GRAY}sha256:{up_dig}{RESET}', inner_w, DARK_GRAY, indent))

    # ------------------------------------------------------------------
    # Step 2: Render optional OCI summary labels, status banner, or L2 modal
    # ------------------------------------------------------------------
    src_url = labels.get('org.opencontainers.image.source') or labels.get('org.opencontainers.image.url') or ''
    desc    = labels.get('org.opencontainers.image.description') or ''
    rev     = labels.get('org.opencontainers.image.revision') or ''
    if src_url or desc or rev:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        if desc:    lines.append(render_full_span_row(f'{GRAY}Summary:   {RESET}{WHITE}{desc}{RESET}', inner_w, DARK_GRAY, indent))
        if src_url: lines.append(render_full_span_row(f'{GRAY}Source:    {RESET}{CYAN}{src_url}{RESET}', inner_w, DARK_GRAY, indent))
        if rev:     lines.append(render_full_span_row(f'{GRAY}Revision:  {RESET}{GRAY}{rev[:40]}{RESET}', inner_w, DARK_GRAY, indent))

    if status_msg:
        ok, msg = status_msg
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GREEN if ok else RED}{BOLD}■ {msg}{RESET}', inner_w, DARK_GRAY, indent))

    if l2_act is not None:
        meta = build_action_steps_and_meta(l2_act, r)
        c_lines, c_off = render_checkpoint_block(meta, inner_w, checkpoint_btn, show_action_info, indent)
        sel_line_idx = len(lines) + c_off
        lines.extend(c_lines)
        return lines, sel_line_idx

    # ------------------------------------------------------------------
    # Step 3: Render Level 1 service actions plus optional logs & raw labels
    # ------------------------------------------------------------------
    actions = get_service_actions(r)
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Service Actions & Diagnostics{RESET} {GRAY}(↑/↓: Select · Enter: Run/Toggle · Esc/←: Back){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    for idx, (act_k, act_lbl) in enumerate(actions):
        is_sel = (idx == sub_idx)
        if is_sel:
            sel_line_idx = len(lines)
            hint = f'{CYAN}[Enter: Back]{RESET}' if act_k == 'back' else f'{CYAN}[Enter: Select]{RESET}'
            lines.append(render_full_span_row(f'{CYAN}{BOLD}❯ {act_lbl}{RESET}  {hint}', inner_w, DARK_GRAY, indent, bg=BG_SEL))
        else:
            lines.append(render_full_span_row(f'  {WHITE}{act_lbl}{RESET}', inner_w, DARK_GRAY, indent))

    if show_logs:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{BOLD}{CYAN}Recent Container Logs (last 20 lines):{RESET}', inner_w, DARK_GRAY, indent))
        for lg in get_container_logs(r, tail=20):
            lines.append(render_full_span_row(f'  {GRAY}{lg}{RESET}', inner_w, DARK_GRAY, indent))

    if show_raw:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{BOLD}{CYAN}Full OCI Labels & Digests:{RESET}', inner_w, DARK_GRAY, indent))
        for d in loc.get('digests') or []:
            lines.append(render_full_span_row(f'  {GRAY}local.digest:{RESET}    {WHITE}{d}{RESET}', inner_w, DARK_GRAY, indent))
        if up.get('top_digest'):
            lines.append(render_full_span_row(f'  {GRAY}upstream.digest:{RESET} {YELLOW}{up["top_digest"]}{RESET}', inner_w, DARK_GRAY, indent))
        for k in sorted(labels.keys()):
            lines.append(render_full_span_row(f'  {GRAY}{k}:{RESET} {WHITE}{labels[k]}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_line_idx


def render_focused_stack_view(
    agg: dict,
    layout: dict,
    sub_idx: int = 0,
    l2_act: str = None,
    checkpoint_btn: int = 2,
    show_action_info: bool = True,
    status_msg=None,
    indent: str = '  ',
):
    """
    Input:
      - Parameters:
          * agg (dict): Stack aggregate dict from stack_aggregate().
          * layout (dict): Layout specification from compute_layout().
          * sub_idx (int): Highlighted Level 1 stack action index (default 0).
          * l2_act (str | None): Active Level 2 checkpoint action key, or None.
          * checkpoint_btn (int): Focused Level 2 button (0=Yes, 1=No, 2=Info).
          * show_action_info (bool): Toggle Level 2 detail text (default True).
          * status_msg (tuple[bool, str] | None): Optional (ok, message) banner.
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals: CYAN, GRAY, DARK_GRAY, WHITE, GREEN, RED,
            BG_SEL, BOLD, RESET.

    Objective:
      Render the Level 1 Focused Stack card listing every child service with
      its state, version status, and local -> upstream summary, followed by
      either a Level 2 Action Checkpoint or stack-level actions.

    Output:
      - Return (tuple[list[str], int]): (lines, sel_line_idx) with exact outer
        box alignment and bottom-right animated ncrush marker.
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ ▾ nextcloud/ (2 services) ... │', ..., '  ╰──...⬡─╯'], 8)
    """
    # ------------------------------------------------------------------
    # Step 1: Render stack header and per-service status list
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    lines = []
    sel_line_idx = 0

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{CYAN}▾ {agg["stack"]}/{RESET} {GRAY}({len(agg["services"])} services){RESET}  '
        f'{DARK_GRAY}│{RESET}  {agg["state_badge"]}  {DARK_GRAY}│{RESET}  {agg["status_badge"]}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(f'{GRAY}Compose: {agg["compose_file"] or "(standalone containers)"}{RESET}', inner_w, DARK_GRAY, indent))
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

    for s in agg['services']:
        lines.append(render_full_span_row(
            f'  {WHITE}{short_child_name(agg["stack"], s["service"]):<20}{RESET}  '
            f'{pad_cell(state_badge(s), 9)}  '
            f'{pad_cell(status_badge(s), 10)}  '
            f'{GRAY}{s["local_short"]} -> {s["upstream_short"]}{RESET}',
            inner_w, DARK_GRAY, indent
        ))

    if status_msg:
        ok, msg = status_msg
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GREEN if ok else RED}{BOLD}■ {msg}{RESET}', inner_w, DARK_GRAY, indent))

    # ------------------------------------------------------------------
    # Step 2: Render Level 2 checkpoint modal or Level 1 stack actions
    # ------------------------------------------------------------------
    if l2_act is not None:
        meta = build_action_steps_and_meta(l2_act, agg)
        c_lines, c_off = render_checkpoint_block(meta, inner_w, checkpoint_btn, show_action_info, indent)
        sel_line_idx = len(lines) + c_off
        lines.extend(c_lines)
        return lines, sel_line_idx

    actions = get_stack_actions(agg)
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Stack Actions{RESET} {GRAY}(↑/↓: Select · Enter: Open · Esc/←: Back){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    for idx, (act_k, act_lbl) in enumerate(actions):
        is_sel = (idx == sub_idx)
        if is_sel:
            sel_line_idx = len(lines)
            hint = f'{CYAN}[Enter: Back]{RESET}' if act_k == 'back' else f'{CYAN}[Enter: Select]{RESET}'
            lines.append(render_full_span_row(f'{CYAN}{BOLD}❯ {act_lbl}{RESET}  {hint}', inner_w, DARK_GRAY, indent, bg=BG_SEL))
        else:
            lines.append(render_full_span_row(f'  {WHITE}{act_lbl}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_line_idx


def render_update_all_checkpoint_view(
    outdated: list,
    mode: str,
    layout: dict,
    checkpoint_btn: int = 2,
    show_action_info: bool = True,
    indent: str = '  ',
):
    """
    Input:
      - Parameters:
          * outdated (list[dict]): Services with status_code in ('update',
            'restart').
          * mode (str): Batch execution mode ('update_all_smart' or
            'update_all_pull').
          * layout (dict): Layout specification from compute_layout().
          * checkpoint_btn (int): Focused Level 2 button (0=Yes, 1=No, 2=Info).
          * show_action_info (bool): Toggle Level 2 impact details (default True).
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals: YELLOW, DARK_GRAY, WHITE, GRAY, GREEN, CYAN,
            BOLD, RESET.

    Objective:
      Render the full-card Batch Update All confirmation checkpoint listing
      every planned per-service operation (pull + recreate vs. pull only),
      deduplicated download size estimates ('(shared img)' for duplicates), and
      the [y]/[n]/[i] confirmation bar.

    Output:
      - Return (tuple[list[str], int]): (lines, sel_line_idx) ready for TUI
        display.
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ Batch Update All │ 2 outdated services ... │', ..., '  ╰──...⬡─╯'], 13)
    """
    # ------------------------------------------------------------------
    # Step 1: Render batch header and planned per-service operations table
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    lines = []
    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{YELLOW}Batch Update All{RESET}  {DARK_GRAY}│{RESET}  '
        f'{WHITE}{len(outdated)} outdated service{"s" if len(outdated) != 1 else ""}{RESET}  '
        f'{DARK_GRAY}│{RESET}  {GRAY}Press m to switch Smart Update / Pull Only{RESET}',
        inner_w, DARK_GRAY, indent
    ))

    extra = [f'  {BOLD}{WHITE}Planned Operations:{RESET}']
    seen_imgs = set()
    for r in outdated:
        is_up = (r.get('state_code') == 'up')
        if mode == 'update_all_pull':
            op = f'{GREEN}pull only{RESET}'
        elif is_up:
            op = f'{YELLOW}pull + recreate{RESET}' if r['status_code'] == 'update' else f'{CYAN}recreate{RESET}'
        else:
            op = f'{GRAY}pull only (stopped){RESET}'
        est = r.get('upstream', {}).get('compressed_size', 0)
        if r['image'] in seen_imgs:
            sz_s = f'{DARK_GRAY}(shared img){RESET}'
        else:
            seen_imgs.add(r['image'])
            sz_s = f'{CYAN}~{fmt_bytes_precise(est)}{RESET}' if est else f'{DARK_GRAY}size n/a{RESET}'
        extra.append(
            f'    {WHITE}{service_label(r):<18}{RESET}  {pad_cell(state_badge(r), 8)}  '
            f'{pad_cell(op, 19)}  {pad_cell(sz_s, 12)}  {GRAY}{r["local_short"]} -> {r["upstream_short"]}{RESET}'
        )

    # ------------------------------------------------------------------
    # Step 2: Attach Level 2 confirmation block and compute cursor offset
    # ------------------------------------------------------------------
    meta = build_action_steps_and_meta(mode, outdated)
    c_lines, c_off = render_checkpoint_block(meta, inner_w, checkpoint_btn, show_action_info, indent, extra_lines=extra)
    sel_line_idx = len(lines) + c_off
    lines.extend(c_lines)
    return lines, sel_line_idx


def render_failure_report_view(failures: list, layout: dict, indent: str = '  '):
    """
    Input:
      - Parameters:
          * failures (list[dict]): Failure records emitted by
            run_streaming_steps(), each containing label, error, and diag.
          * layout (dict): Layout specification from compute_layout().
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals: RED, DARK_GRAY, WHITE, GRAY, GREEN, CYAN,
            BOLD, RESET.

    Objective:
      Render a grouped Failure Diagnosis & Solutions card that consolidates
      identical root causes (e.g. multiple 429 rate-limit failures) into one
      clear verdict, affected-service list, wrapped cause, raw error excerpt,
      and numbered remediation steps.

    Output:
      - Return (tuple[list[str], int]): (lines, 0) where lines is the list of
        exact-width boxed ANSI lines.
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ Failure Diagnosis & Solutions │ 1 failed step ... │', ..., '  ╰──...⬡─╯'], 0)
    """
    # ------------------------------------------------------------------
    # Step 1: Render card header and group failures by root-cause title
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    lines = []
    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{RED}Failure Diagnosis & Solutions{RESET}  {DARK_GRAY}│{RESET}  '
        f'{WHITE}{len(failures)} failed step{"s" if len(failures) != 1 else ""}{RESET}  '
        f'{DARK_GRAY}│{RESET}  {GRAY}Press Enter / Esc / q to return{RESET}',
        inner_w, DARK_GRAY, indent
    ))

    # Group failures by root-cause title so 5 identical 429s show one super clear diagnosis + list
    grouped = OrderedDict()
    for f in failures:
        title = f['diag']['title']
        grouped.setdefault(title, []).append(f)

    # ------------------------------------------------------------------
    # Step 2: Render wrapped diagnosis, raw error excerpt, and fix steps
    # ------------------------------------------------------------------
    wrap_w = max(44, inner_w - 10)
    for title, items in grouped.items():
        diag = items[0]['diag']
        cat_col = diag['cat_col']
        badge = f'{cat_col}{BOLD}[{diag["category"]}]{RESET}'
        compose_verdict = (
            f'{RED}Compose config issue{RESET}'
            if diag['is_compose_bug']
            else f'{GREEN}Compose files are OK (not a config mistake){RESET}'
        )

        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{badge}  {BOLD}{WHITE}{title}{RESET}', inner_w, DARK_GRAY, indent))
        lines.append(render_full_span_row(f'  {GRAY}Verdict:  {RESET}{compose_verdict}', inner_w, DARK_GRAY, indent))

        affected = ', '.join(it['label'] for it in items)
        for ci, aln in enumerate(textwrap.wrap(affected, width=wrap_w - 10)):
            pfx = f'  {GRAY}Affected: {RESET}' if ci == 0 else '            '
            lines.append(render_full_span_row(f'{pfx}{WHITE}{aln}{RESET}', inner_w, DARK_GRAY, indent))

        for ci, cln in enumerate(textwrap.wrap(diag['cause'], width=wrap_w - 10)):
            pfx = f'  {GRAY}Why:      {RESET}' if ci == 0 else '            '
            lines.append(render_full_span_row(f'{pfx}{GRAY}{cln}{RESET}', inner_w, DARK_GRAY, indent))

        raw_err = items[0]['error']
        if raw_err:
            for ci, eln in enumerate(textwrap.wrap(raw_err, width=wrap_w - 10)[:2]):
                pfx = f'  {GRAY}Error:    {RESET}' if ci == 0 else '            '
                lines.append(render_full_span_row(f'{pfx}{RED}{eln}{RESET}', inner_w, DARK_GRAY, indent))

        lines.append(render_full_span_row(f'  {BOLD}{CYAN}How to Fix:{RESET}', inner_w, DARK_GRAY, indent))
        for fix in diag['fixes']:
            for fi, fln in enumerate(textwrap.wrap(fix, width=wrap_w - 6)):
                bullet = f'    {CYAN}->{RESET} ' if fi == 0 else '       '
                lines.append(render_full_span_row(f'{bullet}{WHITE}{fln}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'  {CYAN}{BOLD}[ Enter / Esc: Back to Overview ]{RESET}   {GRAY}(Press f on Overview to reopen this report anytime){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, 0


def render_hygiene_view(
    hyg: dict,
    layout: dict,
    sub_idx: int = 0,
    l2_act: str = None,
    checkpoint_btn: int = 2,
    show_action_info: bool = True,
    status_msg=None,
    interactive: bool = True,
    indent: str = '  ',
):
    """
    Input:
      - Parameters:
          * hyg (dict): Parsed Docker storage hygiene dict from
            parse_docker_df() (or error/empty dict).
          * layout (dict): Layout specification from compute_layout().
          * sub_idx (int): Highlighted Level 1 cleanup action index (default 0).
          * l2_act (str | None): Active Level 2 prune checkpoint key, or None.
          * checkpoint_btn (int): Focused Level 2 button (0=Yes, 1=No, 2=Info).
          * show_action_info (bool): Toggle Level 2 detail text (default True).
          * status_msg (tuple[bool, str] | None): Optional (ok, message) banner.
          * interactive (bool): If True, append Level 2 modal or interactive
            cleanup menu; if False, close card for static --hygiene output.
          * indent (str): Leading indentation spaces (default '  ').
      - External Sources:
          * Module theme globals: CYAN, DARK_GRAY, RED, WHITE, YELLOW, GREEN,
            GRAY, BG_SEL, BOLD, RESET.

    Objective:
      Render the Docker Storage & Stale Image/Volume/Cache Hygiene card.
      Processing rules:
        1. Short-circuit unavailable/error hygiene payloads into a compact
           UNAVAILABLE diagnostic card.
        2. Render the 4-row resource breakdown (Images, Volumes, BuildCache,
           Containers) flagging reclaimable storage and timeout fallbacks.
        3. Spotlight up to 8 stale/unused images and up to 5 largest local
           volumes (highlighting >= 10 GB or unattached volumes).
        4. Close cleanly in static mode, or append the Level 2 confirmation
           modal / Level 1 cleanup action menu in interactive mode.

    Output:
      - Return (tuple[list[str], int]): (lines, sel_line_idx) with exact outer
        alignment and bottom-right ncrush marker.
      - Side Effects: None (pure rendering function).

    Example Output:
      (['  ╭──────...──────╮', '  │ Docker Storage & Cleanup │ Total: ... │', ..., '  ╰──...⬡─╯'], 22)
    """
    # ------------------------------------------------------------------
    # Step 1: Handle unavailable hygiene state or render resource summary
    # ------------------------------------------------------------------
    inner_w = layout['inner_w']
    lines = []
    sel_line_idx = 0

    lines.append(render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent))
    if not hyg or not hyg.get('ok'):
        lines.append(render_full_span_row(
            f'{BOLD}{CYAN}Docker Storage & Cleanup{RESET}  {DARK_GRAY}│{RESET}  {RED}■ UNAVAILABLE{RESET}',
            inner_w, DARK_GRAY, indent
        ))
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(
            f'  {RED}{hyg.get("error", "Could not query /var/run/docker.sock") if hyg else "Not scanned"}{RESET}',
            inner_w, DARK_GRAY, indent
        ))
        lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=interactive))
        return lines, 0

    tot_s = fmt_bytes_precise(hyg['total_disk_bytes'])
    rec_b = hyg['total_reclaimable_bytes']
    rec_s = fmt_bytes_precise(rec_b)
    rec_col = YELLOW if rec_b >= 500_000_000 else GREEN

    lines.append(render_full_span_row(
        f'{BOLD}{CYAN}Docker Storage & Cleanup{RESET}  {DARK_GRAY}│{RESET}  '
        f'{WHITE}Total: {tot_s}{RESET}  {DARK_GRAY}│{RESET}  '
        f'{rec_col}{BOLD}Reclaimable: {rec_s}{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))

    # Resource summary rows
    im_rec_col = YELLOW if hyg['images_reclaimable'] > 0 else GREEN
    vl_rec_col = YELLOW if hyg['volumes_reclaimable'] > 0 else GREEN
    bc_rec_col = YELLOW if hyg['build_cache_reclaimable'] > 0 else GREEN
    vol_note = f' {YELLOW}(timeout fallback){RESET}' if hyg.get('volumes_skipped') else ''

    lines.append(render_full_span_row(
        f'  {GRAY}Images:     {RESET}{WHITE}{hyg["images_total"]:<3}{RESET} {GRAY}({hyg["images_active"]} act){RESET}  '
        f'{WHITE}{fmt_bytes_precise(hyg["images_size"]):<9}{RESET} '
        f'{im_rec_col}{fmt_bytes_precise(hyg["images_reclaimable"])} rec{RESET}  '
        f'{GRAY}({len(hyg["dangling_images"])} dang · {len(hyg["unused_images"])} unused){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'  {GRAY}Volumes:    {RESET}{WHITE}{hyg["volumes_total"]:<3}{RESET} {GRAY}({hyg["volumes_active"]} act){RESET}  '
        f'{WHITE}{fmt_bytes_precise(hyg["volumes_size"]):<9}{RESET} '
        f'{vl_rec_col}{fmt_bytes_precise(hyg["volumes_reclaimable"])} rec{RESET}  '
        f'{GRAY}({hyg["volumes_unused"]} unattached){RESET}{vol_note}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'  {GRAY}BuildCache: {RESET}{WHITE}{hyg["build_cache_total"]:<3}{RESET} {GRAY}items  {RESET}  '
        f'{WHITE}{fmt_bytes_precise(hyg["build_cache_size"]):<9}{RESET} '
        f'{bc_rec_col}{fmt_bytes_precise(hyg["build_cache_reclaimable"])} rec{RESET}',
        inner_w, DARK_GRAY, indent
    ))
    lines.append(render_full_span_row(
        f'  {GRAY}Containers: {RESET}{WHITE}{hyg["containers_total"]:<3}{RESET} '
        f'{GREEN}{hyg["containers_running"]} up{RESET} {GRAY}· {hyg["containers_stopped"]} stopped{RESET}  '
        f'{WHITE}{fmt_bytes_precise(hyg["containers_rw_size"]):<10}{RESET} {GRAY}(writable layers){RESET}',
        inner_w, DARK_GRAY, indent
    ))

    # ------------------------------------------------------------------
    # Step 2: Spotlight stale/unused images and largest local volumes
    # ------------------------------------------------------------------
    stale_imgs = list(hyg.get('dangling_images') or []) + list(hyg.get('unused_images') or [])
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Stale & Unused Images{RESET} {GRAY}({len(stale_imgs)} total — 0 containers attached){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    if not stale_imgs:
        lines.append(render_full_span_row(f'  {GREEN}■ Clean — no dangling or unused images on disk.{RESET}', inner_w, DARK_GRAY, indent))
    else:
        max_show = 8
        for im in stale_imgs[:max_show]:
            badge = f'{YELLOW}DANGLE{RESET}' if im['dangling'] else f'{CYAN}UNUSED{RESET}'
            dt_s = im['created'][2:] if len(im['created']) == 10 else im['created']
            tag_w = max(20, inner_w - 44)
            tag_disp = truncate_ansi(im['tag'], tag_w)
            lines.append(render_full_span_row(
                f'  {badge}  {WHITE}{pad_cell(tag_disp, tag_w)}{RESET}  '
                f'{YELLOW}{fmt_bytes_precise(im["unique_size"]):>8}{RESET} '
                f'{GRAY}({fmt_bytes_precise(im["size"])} · {dt_s}){RESET}',
                inner_w, DARK_GRAY, indent
            ))
        if len(stale_imgs) > max_show:
            lines.append(render_full_span_row(
                f'  {GRAY}... +{len(stale_imgs) - max_show} more stale/unused image(s){RESET}',
                inner_w, DARK_GRAY, indent
            ))

    # Largest Local Volumes
    top_vols = [v for v in (hyg.get('top_volumes') or []) if v['size'] > 0 or v['links'] == 0]
    if top_vols:
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(
            f'{BOLD}{WHITE}Local Volumes on Docker Root{RESET} {GRAY}(largest first — check for oversized volumes on /){RESET}',
            inner_w, DARK_GRAY, indent
        ))
        for v in top_vols[:5]:
            vcol = YELLOW if (v['size'] >= 10_000_000_000 or v['links'] == 0) else WHITE
            st_lbl = f'{YELLOW}UNUSED{RESET}' if v['links'] == 0 else f'{GRAY}{v["links"]} link{"s" if v["links"] != 1 else ""}{RESET}'
            vname_w = max(24, inner_w - 32)
            vname = truncate_ansi(v['name'], vname_w)
            lines.append(render_full_span_row(
                f'  {vcol}{pad_cell(vname, vname_w)}{RESET}  '
                f'{vcol}{fmt_bytes_precise(v["size"]):>10}{RESET}  {st_lbl}',
                inner_w, DARK_GRAY, indent
            ))

    if status_msg:
        ok, msg = status_msg
        lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
        lines.append(render_full_span_row(f'{GREEN if ok else RED}{BOLD}■ {msg}{RESET}', inner_w, DARK_GRAY, indent))

    # ------------------------------------------------------------------
    # Step 3: Close static card, render L2 modal, or render cleanup menu
    # ------------------------------------------------------------------
    if not interactive:
        lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=False))
        return lines, 0

    if l2_act is not None:
        meta = build_hygiene_action_meta(l2_act, hyg)
        c_lines, c_off = render_checkpoint_block(meta, inner_w, checkpoint_btn, show_action_info, indent)
        sel_line_idx = len(lines) + c_off
        lines.extend(c_lines)
        return lines, sel_line_idx

    actions = get_hygiene_actions(hyg)
    lines.append(render_junction_line([inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{BOLD}{WHITE}Cleanup Actions{RESET} {GRAY}(↑/↓: Select · Enter: Open Checkpoint · Esc/←: Back){RESET}',
        inner_w, DARK_GRAY, indent
    ))
    for idx, (act_k, act_lbl) in enumerate(actions):
        is_sel = (idx == sub_idx)
        if is_sel:
            sel_line_idx = len(lines)
            hint = f'{CYAN}[Enter: Back]{RESET}' if act_k == 'back' else f'{CYAN}[Enter: Select]{RESET}'
            lines.append(render_full_span_row(f'{CYAN}{BOLD}❯ {act_lbl}{RESET}  {hint}', inner_w, DARK_GRAY, indent, bg=BG_SEL))
        else:
            lines.append(render_full_span_row(f'  {WHITE}{act_lbl}{RESET}', inner_w, DARK_GRAY, indent))

    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=True))
    return lines, sel_line_idx


def render_static(telemetry: dict, updates_only: bool = False):
    """
    Input:
      - Parameters:
          * telemetry (dict): Full telemetry payload from collect_all().
          * updates_only (bool): Show only update/restart/error services
            (default False).
      - External Sources:
          * Terminal width & TTY state: sys.stdout.isatty(),
            shutil.get_terminal_size((108, 36)).

    Objective:
      Print a single non-interactive snapshot of the Level 0 Overview card to
      stdout (clamping non-TTY piped width to at least 108 cols so redirected
      output never wraps artificially) framed by blank padding lines.

    Output:
      - Return (None): Prints rendered card to stdout.
      - Side Effects: Writes multi-line ANSI table to sys.stdout.

    Example Output:
      None  # prints boxed overview card with static dim ⬡ marker to stdout
    """
    term_cols = shutil.get_terminal_size((108, 36)).columns if sys.stdout.isatty() else 108
    layout = compute_layout(max(108, term_cols) if not sys.stdout.isatty() else term_cols)
    lines, _, _ = render_overview_card(telemetry, layout, updates_only=updates_only, interactive=False, indent=' ')
    print()
    for ln in lines:
        print(ln)
    print()


def collect_docker_zero_trust(timeout: float = 10.0, on_progress=None) -> dict:
    """
    Input:
      - Parameters:
          * timeout (float): Subprocess timeout in seconds (default 10.0).
          * on_progress (callable | None): Optional spinner progress callback.
      - External Sources:
          * Subprocesses (read-only): `docker ps -q` and `docker inspect <ids>`.

    Objective:
      Evaluate every running Docker container against Zero Trust workload
      isolation principles without modifying containers or contacting external
      registries:
        1. Flag Privileged containers (HIGH).
        2. Flag host network/PID namespaces and /var/run/docker.sock mounts (MED).
        3. Flag floating unpinned tags (missing @sha256: and tag in latest/1/2/3/9),
           wildcard 0.0.0.0/:: published ports, and root container user (INFO).
        4. Compute an overall workload Zero Trust verdict and compliance score.

    Output:
      - Return (dict): Keys verdict ('COMPLIANT'|'WARN'|'NON-COMPLIANT'),
        score_pct (int), containers_checked (int), error (str), containers
        (list[dict]), counts (dict[str, int]).
      - Side Effects: Read-only local Docker Engine queries via subprocess.

    Example Output:
      {
          'verdict': 'WARN',
          'score_pct': 75,
          'containers_checked': 12,
          'error': '',
          'containers': [{'name': 'caddy', 'image': 'caddy:2', 'severity': 'INFO', 'issues': ['floating-tag', 'wildcard-port']}],
          'counts': {'HIGH': 0, 'MED': 2, 'INFO': 6, 'PASS': 4},
      }
    """
    # Step 1: Enumerate running container IDs via read-only docker ps.
    if on_progress:
        on_progress(pct=15, detail='listing running containers')
    try:
        ps_res = subprocess.run(['docker', 'ps', '-q'], capture_output=True, text=True, timeout=timeout)
    except Exception as exc:
        # Fail-closed: surface Docker CLI error cleanly.
        return {'verdict': 'NON-COMPLIANT', 'score_pct': 0, 'containers_checked': 0, 'error': str(exc), 'containers': [], 'counts': {'HIGH': 1, 'MED': 0, 'INFO': 0, 'PASS': 0}}
    if ps_res.returncode != 0:
        return {'verdict': 'NON-COMPLIANT', 'score_pct': 0, 'containers_checked': 0, 'error': ps_res.stderr.strip()[:160], 'containers': [], 'counts': {'HIGH': 1, 'MED': 0, 'INFO': 0, 'PASS': 0}}

    cids = [c.strip() for c in ps_res.stdout.splitlines() if c.strip()]
    if not cids:
        return {'verdict': 'COMPLIANT', 'score_pct': 100, 'containers_checked': 0, 'error': '', 'containers': [], 'counts': {'HIGH': 0, 'MED': 0, 'INFO': 0, 'PASS': 0}}

    if on_progress:
        on_progress(pct=55, detail=f'inspecting {len(cids)} containers')
    try:
        ins_res = subprocess.run(['docker', 'inspect'] + cids, capture_output=True, text=True, timeout=timeout)
        inspected = json.loads(ins_res.stdout) if ins_res.returncode == 0 else []
    except Exception as exc:
        # Fail-closed: report inspect failure explicitly.
        return {'verdict': 'NON-COMPLIANT', 'score_pct': 0, 'containers_checked': 0, 'error': str(exc), 'containers': [], 'counts': {'HIGH': 1, 'MED': 0, 'INFO': 0, 'PASS': 0}}

    rows = []
    counts = {'HIGH': 0, 'MED': 0, 'INFO': 0, 'PASS': 0}
    for c in inspected:
        cname = (c.get('Name') or '').lstrip('/')
        cfg = c.get('Config') or {}
        hc = c.get('HostConfig') or {}
        img = str(cfg.get('Image') or '')
        issues = []
        sev = 'PASS'

        if hc.get('Privileged'):
            issues.append('privileged')
            sev = 'HIGH'
        if hc.get('NetworkMode') == 'host':
            issues.append('host-net')
            if sev != 'HIGH':
                sev = 'MED'
        if hc.get('PidMode') == 'host':
            issues.append('host-pid')
            if sev != 'HIGH':
                sev = 'MED'
        if any('/docker.sock' in str(m.get('Source') or '') for m in (c.get('Mounts') or [])):
            issues.append('docker.sock')
            if sev != 'HIGH':
                sev = 'MED'

        tag = img.rsplit(':', 1)[-1] if (':' in img and '@sha256:' not in img) else ''
        if '@sha256:' not in img and tag in ('', 'latest', '1', '2', '3', '9'):
            issues.append('floating-tag')
            if sev == 'PASS':
                sev = 'INFO'
        pb = hc.get('PortBindings') or {}
        has_wild = any(
            (b.get('HostIp') in ('', '0.0.0.0', '::', None))
            for blist in pb.values() if isinstance(blist, list) for b in blist if isinstance(b, dict)
        )
        if has_wild:
            issues.append('wildcard-port')
            if sev == 'PASS':
                sev = 'INFO'
        if str(cfg.get('User') or '').strip() in ('', '0', 'root'):
            issues.append('root-user')
            if sev == 'PASS':
                sev = 'INFO'

        counts[sev] += 1
        rows.append({'name': cname, 'image': img, 'severity': sev, 'issues': issues})

    rows.sort(key=lambda r: ({'HIGH': 0, 'MED': 1, 'INFO': 2, 'PASS': 3}[r['severity']], r['name'].lower()))
    if on_progress:
        on_progress(pct=100, detail='done')
    total = len(rows)
    clean_eq = counts['PASS'] + 0.85 * counts['INFO'] + 0.4 * counts['MED']
    score_pct = int(round((clean_eq / max(1, total)) * 100))
    verdict = 'NON-COMPLIANT' if counts['HIGH'] else ('WARN' if counts['MED'] else 'COMPLIANT')
    return {
        'verdict': verdict,
        'score_pct': score_pct,
        'containers_checked': total,
        'error': '',
        'containers': rows,
        'counts': counts,
    }


def render_zero_trust_static(zt: dict):
    """
    Input:
      - Parameters:
          * zt (dict): Payload from collect_docker_zero_trust().
      - External Sources: Terminal width & TTY state via shutil.get_terminal_size().

    Objective:
      Print a single non-interactive ncrush Docker Zero Trust Workload Posture
      card to stdout for standalone 'dockver -z' invocations.

    Output:
      - Return (None): Prints rendered Zero Trust card to stdout.
      - Side Effects: Writes multi-line ANSI card to sys.stdout.

    Example Output:
      None  # prints boxed DOCKVER ZERO TRUST card with symmetric ╰─⠋───⬡─╯ footer
    """
    term_cols = shutil.get_terminal_size((108, 36)).columns if sys.stdout.isatty() else 108
    layout = compute_layout(max(108, term_cols) if not sys.stdout.isatty() else term_cols)
    inner_w = layout['inner_w']
    indent = ' '
    v = zt['verdict']
    vcol = GREEN if v == 'COMPLIANT' else (YELLOW if v == 'WARN' else RED)
    cnts = zt['counts']
    rem_w = max(40, inner_w - 41)
    w_img = max(20, int(rem_w * 0.45))
    w_cols = [22, 8, w_img, rem_w - w_img]
    aligns = ['left', 'left', 'left', 'left']

    lines = [
        render_junction_line([], [inner_w - 2], '╭', '╮', '─', DARK_GRAY, indent),
        render_full_span_row(
            f'{BOLD}{CYAN}DOCKVER ZERO TRUST{RESET} {GRAY}— {vcol}{BOLD}{v} ({zt["score_pct"]}%){RESET}  '
            f'{DARK_GRAY}│{RESET}  {RED if cnts["HIGH"] else GREEN}{cnts["HIGH"]} HIGH{RESET} · '
            f'{YELLOW if cnts["MED"] else GRAY}{cnts["MED"]} MED{RESET} · {CYAN}{cnts["INFO"]} INFO{RESET} · '
            f'{GREEN}{cnts["PASS"]} PASS{RESET}  {GRAY}({zt["containers_checked"]} running){RESET}',
            inner_w, DARK_GRAY, indent,
        ),
        render_junction_line([inner_w - 2], w_cols, '├', '┤', '─', DARK_GRAY, indent),
        render_grid_row(
            [f'{BOLD}{WHITE}{h}{RESET}' for h in ('CONTAINER', 'SEV', 'IMAGE', 'ZERO TRUST FLAGS')],
            w_cols, aligns, DARK_GRAY, indent,
        ),
        render_junction_line(w_cols, w_cols, '├', '┤', '─', DARK_GRAY, indent),
    ]
    if zt.get('error'):
        lines.append(render_full_span_row(f'{RED}✖ Docker error: {zt["error"]}{RESET}', inner_w, DARK_GRAY, indent))
    else:
        for r in zt['containers']:
            sev = r['severity']
            scol = RED if sev == 'HIGH' else (YELLOW if sev == 'MED' else (CYAN if sev == 'INFO' else GREEN))
            badge = f'{scol}■ {sev}{RESET}'
            flags = ', '.join(r['issues']) if r['issues'] else 'clean'
            lines.append(render_grid_row(
                [f'{WHITE}{r["name"]}{RESET}', badge, f'{GRAY}{r["image"]}{RESET}', f'{scol if sev != "PASS" else GREEN}{flags}{RESET}'],
                w_cols, aligns, DARK_GRAY, indent,
            ))
    lines.append(render_junction_line(w_cols if not zt.get('error') else [inner_w - 2], [inner_w - 2], '├', '┤', '─', DARK_GRAY, indent))
    lines.append(render_full_span_row(
        f'{GRAY}Read-only Zero Trust inspection (zero image pulls, zero container mutations). Run {CYAN}dockver -A -s{GRAY} for upstream digest drift.{RESET}',
        inner_w, DARK_GRAY, indent,
    ))
    lines.append(render_junction_line([inner_w - 2], [], '╰', '╯', '─', DARK_GRAY, indent, sig=True, sig_animated=False))
    print()
    for ln in lines:
        print(ln)
    print()


def render_hygiene_static(hyg: dict):
    """
    Input:
      - Parameters:
          * hyg (dict): Parsed Docker hygiene telemetry dict from
            collect_docker_hygiene().
      - External Sources:
          * Terminal width & TTY state: sys.stdout.isatty(),
            shutil.get_terminal_size((108, 36)).

    Objective:
      Print a single non-interactive Docker Storage & Cleanup card to stdout
      for standalone 'dockver --hygiene' invocations.

    Output:
      - Return (None): Prints rendered hygiene card to stdout.
      - Side Effects: Writes multi-line ANSI card to sys.stdout.

    Example Output:
      None  # prints boxed Docker Storage & Cleanup card to stdout
    """
    term_cols = shutil.get_terminal_size((108, 36)).columns if sys.stdout.isatty() else 108
    layout = compute_layout(max(108, term_cols) if not sys.stdout.isatty() else term_cols)
    lines, _ = render_hygiene_view(hyg, layout, interactive=False, indent=' ')
    print()
    for ln in lines:
        print(ln)
    print()


################################################################################
# Interactive Terminal UI (Progressive Drill-Down: Level 0 -> Level 1 -> Level 2)
################################################################################

def _parse_key_from_fd(fd: int):
    """
    Input:
      - Parameters:
          * fd (int): Readable cbreak/raw terminal file descriptor with at
            least one byte pending.
      - External Sources:
          * Terminal input stream via os.read(fd, 1) and select.select().

    Objective:
      Decode a single keypress, Unix/Emacs control key, Meta/Alt combo, or
      ANSI/VT100 escape sequence (arrows, Home, End, PgUp, PgDn, Alt+V, bare
      ESC, Enter, Space, Backspace, Ctrl+B/C/D/F/L/N/P/U/V, or literal UTF-8
      character) from a cbreak TTY file descriptor using 40ms escape timeouts.

    Output:
      - Return (str): Canonical key token ('UP', 'DOWN', 'LEFT', 'RIGHT',
        'HOME', 'END', 'PGUP', 'PGDN', 'ALT_V', 'ESC', 'ENTER', 'SPACE',
        'BACKSPACE', 'CTRL_B', 'CTRL_C', 'CTRL_D', 'CTRL_F', 'CTRL_L',
        'CTRL_N', 'CTRL_P', 'CTRL_U', 'CTRL_V', or single UTF-8 character).
      - Side Effects: Consumes 1 to 4 bytes from fd.

    Example Output:
      'CTRL_L'
      'ENTER'
      'q'
    """
    ch = os.read(fd, 1).decode('utf-8', errors='ignore')
    if ch == '\x1b':
        rlist2, _, _ = select.select([fd], [], [], 0.04)
        if rlist2:
            ch2 = os.read(fd, 1).decode('utf-8', errors='ignore')
            if ch2 in ('v', 'V'):
                return 'ALT_V'
            if ch2 in ('[', 'O'):
                rlist3, _, _ = select.select([fd], [], [], 0.04)
                if rlist3:
                    ch3 = os.read(fd, 1).decode('utf-8', errors='ignore')
                    if ch3 == 'A': return 'UP'
                    if ch3 == 'B': return 'DOWN'
                    if ch3 == 'C': return 'RIGHT'
                    if ch3 == 'D': return 'LEFT'
                    if ch3 == 'H': return 'HOME'
                    if ch3 == 'F': return 'END'
                    if ch3 in ('1', '4', '5', '6', '7', '8'):
                        if select.select([fd], [], [], 0.02)[0]:
                            os.read(fd, 1)
                        if ch3 in ('1', '7'): return 'HOME'
                        if ch3 in ('4', '8'): return 'END'
                        return 'PGUP' if ch3 == '5' else 'PGDN'
        return 'ESC'
    if ch in ('\r', '\n'): return 'ENTER'
    if ch == ' ':          return 'SPACE'
    if ch in ('\x7f', '\x08'): return 'BACKSPACE'
    if ch == '\x02':       return 'CTRL_B'
    if ch == '\x03':       return 'CTRL_C'
    if ch == '\x04':       return 'CTRL_D'
    if ch == '\x06':       return 'CTRL_F'
    if ch == '\x0c':       return 'CTRL_L'
    if ch == '\x0e':       return 'CTRL_N'
    if ch == '\x10':       return 'CTRL_P'
    if ch == '\x15':       return 'CTRL_U'
    if ch == '\x16':       return 'CTRL_V'
    return ch


def read_key(timeout: float = 0.5):
    """
    Input:
      - Parameters:
          * timeout (float): Maximum seconds to block waiting for stdin input
            (default 0.5).
      - External Sources:
          * Terminal input stream: sys.stdin (fileno, select.select, os.read).

    Objective:
      Wait up to timeout seconds for a single keypress on stdin and decode it
      via _parse_key_from_fd(), returning None on timeout.

    Output:
      - Return (str | None): Decoded key token from _parse_key_from_fd(), or
        None if no input arrived within timeout.
      - Side Effects: Reads from sys.stdin when input is available.

    Example Output:
      'DOWN'
      None
    """
    fd = sys.stdin.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout)
    if not rlist:
        return None
    return _parse_key_from_fd(fd)


def read_key_pulsed(timeout: float = 0.5, marker_pos=None, term_size=None, braille_pos=None):
    """
    Input:
      - Parameters:
          * timeout (float): Total poll window in seconds before returning None
            (default 0.5).
          * marker_pos (tuple[int, int] | None): Optional 1-based (row, col)
            location of the bottom-right ncrush ⬡/⬢ border marker to animate.
          * term_size (tuple[int, int] | None): Previous (cols, rows) tuple
            used to detect terminal resize events.
          * braille_pos (tuple[int, int] | None): Optional 1-based (row, col)
            location of the bottom-left ncrush Braille border heartbeat cell.
      - External Sources:
          * Terminal streams & size: sys.stdin, sys.stdout,
            shutil.get_terminal_size(), time.monotonic().

    Objective:
      Poll stdin in 60ms slices (~16.6 fps) so both the bottom-left Braille
      cell and bottom-right ⬡/⬢ marker breathe smoothly in one atomic CSI CUP
      write while remaining instantly responsive to keypresses and resizes.

    Output:
      - Return (str | None): Decoded key token, 'RESIZE' if terminal dimensions
        changed, or None when timeout expires.
      - Side Effects: Writes 1-cell ANSI cursor-position updates to sys.stdout
        when braille_pos or marker_pos is provided; reads sys.stdin on input.

    Example Output:
      'ENTER'
      'RESIZE'
      None
    """
    fd = sys.stdin.fileno()
    deadline = time.monotonic() + timeout
    tick = 0.06
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        rlist, _, _ = select.select([fd], [], [], min(tick, rem))
        if rlist:
            return _parse_key_from_fd(fd)
        if term_size is not None and shutil.get_terminal_size(term_size) != term_size:
            return 'RESIZE'
        pulse_buf = []
        if braille_pos is not None:
            br, bc = braille_pos
            pulse_buf.append(f'\033[{br};{bc}H{ncrush_braille(animated=True)}')
        if marker_pos is not None:
            r, c = marker_pos
            pulse_buf.append(f'\033[{r};{c}H{ncrush_sig(animated=True)}')
        if pulse_buf:
            sys.stdout.write(''.join(pulse_buf))
            sys.stdout.flush()


def build_breadcrumb(focus, l2_act):
    """
    Input:
      - Parameters:
          * focus (tuple[str, Any] | None): Active Level 1 focus tuple: None
            (Overview), ('service', id), ('folder', stack), ('update_all', mode),
            ('hygiene', None), or ('failures', None).
          * l2_act (str | None): Active Level 2 action checkpoint key, or None.
      - External Sources:
          * Module theme globals: CYAN, GRAY, YELLOW, DARK_GRAY, BOLD, RESET.

    Objective:
      Build the top-bar navigation breadcrumb trail (e.g.
      'Overview ❯ nextcloud/nextcloud ❯ pull_up') highlighting the currently
      active drill-down depth.

    Output:
      - Return (str): ANSI-styled breadcrumb string joined by ' ❯ '.
      - Side Effects: None (pure function).

    Example Output:
      '\\033[38;5;117mOverview\\033[0m'
      '\\033[38;5;245mOverview\\033[0m \\033[38;5;238m❯\\033[0m \\033[38;5;117m\\033[1mStorage & Cleanup\\033[0m'
    """
    crumbs = [f'{CYAN if focus is None else GRAY}Overview{RESET}']
    if focus is not None:
        ftype, fid = focus
        is_l1 = (l2_act is None)
        if ftype == 'folder':
            lbl = f'{fid}/'
        elif ftype == 'failures':
            lbl = 'Failure Diagnosis'
        elif ftype == 'update_all':
            lbl = 'Update All'
        elif ftype == 'hygiene':
            lbl = 'Storage & Cleanup'
        else:
            lbl = str(fid)
        crumbs.append(f'{CYAN if is_l1 else GRAY}{BOLD if is_l1 else ""}{lbl}{RESET}')
    if l2_act is not None:
        crumbs.append(f'{YELLOW}{BOLD}{l2_act}{RESET}')
    return f' {DARK_GRAY}❯{RESET} '.join(crumbs)


def run_interactive(telemetry: dict, updates_only: bool = False, workers: int = 8):
    """
    Input:
      - Parameters:
          * telemetry (dict): Initial scan telemetry dict from collect_all().
          * updates_only (bool): Initial updates-only filter toggle (default False).
          * workers (int): Parallel worker count reused on interactive 'r'
            full rescan (default 8).
      - External Sources:
          * Terminal TTY & signals: sys.stdin (termios, tty.setcbreak),
            sys.stdout (alternate screen ESC[?1049h/l, cursor hide/show),
            shutil.get_terminal_size(), signal.SIGINT / signal.SIGTERM.
          * Docker Engine & registries (triggered interactively via
            run_streaming_steps(), refresh_services(), collect_all(), and
            collect_docker_hygiene()).

    Objective:
      Run the interactive alternate-screen TUI event loop implementing
      progressive drill-down (Level 0 Overview -> Level 1 Service/Stack/
      Hygiene/Failures -> Level 2 Action Checkpoint -> Live Streaming Execution).
      Processing rules:
        1. Initialize navigation state, save termios attributes, and install
           SIGINT/SIGTERM cleanup handlers that always restore terminal mode
           and exit the alternate screen.
        2. Enter alternate screen + cbreak mode and loop: render the active
           view, clamp viewport scroll_offset around selected_line_idx, flush
           to stdout, and await pulsed keypress/resize input.
        3. Dispatch keys by active view depth (Failure Report -> Update All ->
           Level 2 Checkpoint -> Level 1 Service/Stack/Hygiene -> Level 0
           Overview), refreshing affected services and hygiene after any
           confirmed mutation.
        4. On clean exit ('q', 'ESC', Ctrl-C), restore terminal attributes in
           finally and print a final static overview snapshot via render_static().

    Output:
      - Return (None): Exits cleanly back to caller after printing final static
        overview (or terminates with exit code 0 on SIGINT/SIGTERM).
      - Side Effects: Manipulates terminal alternate buffer, cursor visibility,
        cbreak mode, and signal handlers; executes user-confirmed Docker pull,
        compose up, restart, and prune operations; prints static summary on exit.

    Example Output:
      None  # interactive session exits and prints static overview table
    """
    # ------------------------------------------------------------------
    # Step 1: Initialize navigation, filter, and modal view state
    # ------------------------------------------------------------------
    focus            = None      # None | ('service', id) | ('folder', stack_name) | ('update_all', mode) | ('failures', None)
    sub_idx          = 0
    l2_act           = None
    checkpoint_btn   = 2
    show_action_info = True
    show_logs        = False
    show_raw         = False
    status_msg       = None
    last_failures    = []
    cursor_idx       = 0
    scroll_offset    = 0
    collapsed_stacks = set()     # multi-service stacks currently folded
    show_help        = False
    recenter_pending = False
    recenter_cycle   = 0
    force_clear      = False

    # ------------------------------------------------------------------
    # Step 2: Save termios state and register SIGINT/SIGTERM cleanup
    # ------------------------------------------------------------------
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    def cleanup_term():
        """Input: None -> Objective: Restore saved termios settings, show cursor, and leave alternate screen -> Output: None."""
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            # Fail-open: TTY fd may already be closed during signal teardown;
            # still emit cursor-show and alt-screen-exit escapes afterward.
            pass
        sys.stdout.write('\033[?25h\033[?1049l')
        sys.stdout.flush()

    def sig_handler(signum, frame):
        """Input: signum, frame -> Objective: Clean up terminal state cleanly on SIGINT/SIGTERM and exit 0 -> Output: SystemExit(0)."""
        cleanup_term()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    def run_busy(msg: str, fn, *args, color=None, progress: bool = True, **kwargs):
        """Input: msg, fn, *args, **kwargs -> Objective: Run blocking TUI refresh inside alternate screen with live Braille spinner -> Output: fn return value."""
        return run_with_spinner(msg, fn, *args, color=color, clear_screen=True, progress=progress, **kwargs)

    # ------------------------------------------------------------------
    # Step 3: Enter alternate screen and run render -> poll -> dispatch loop
    # ------------------------------------------------------------------
    try:
        sys.stdout.write('\033[?1049h\033[?25l')
        sys.stdout.flush()
        tty.setcbreak(fd)

        while True:
            # Step 3a: Render header, active view body, footer, and viewport slice
            term_cols, term_rows = shutil.get_terminal_size((108, 36))
            layout = compute_layout(term_cols)
            lines = []
            selected_line_idx = 0

            crumb = build_breadcrumb(focus, l2_act)
            nav_help = (
                'Press ? / Esc / Enter to close help'
                if show_help else (
                    '↑/↓ · v/V: Pg · Space: Fold · a: Update All · c: Cleanup · u: Updates · ?: Help · q: Quit'
                    if focus is None else
                    '↑/↓: Select · Enter: Open · Esc/←: Up One Level · ?: Help · q: Quit'
                )
            )
            lines.append(
                f'  {BOLD}{CYAN}dockver{RESET} {GRAY}v{VERSION}{RESET}  '
                f'{DARK_GRAY}│{RESET}  {crumb}  '
                f'{DARK_GRAY}│{RESET}  {GRAY}{nav_help}{RESET}'
            )

            entries = []
            if show_help:
                h_lines, h_sel = render_keymap_help_view(layout, indent='  ')
                selected_line_idx = len(lines) + h_sel
                lines.extend(h_lines)
            elif focus is None:
                # Pre-compute entry count to clamp cursor safely
                tmp_entries = build_overview_entries(telemetry, updates_only, collapsed_stacks, interactive=True)
                if tmp_entries:
                    cursor_idx = max(0, min(cursor_idx, len(tmp_entries) - 1))
                else:
                    cursor_idx = 0
                c_lines, c_sel, entries = render_overview_card(
                    telemetry, layout,
                    updates_only=updates_only,
                    collapsed_stacks=collapsed_stacks,
                    cursor_idx=cursor_idx,
                    interactive=True,
                    indent='  ',
                )
                selected_line_idx = len(lines) + c_sel
                lines.extend(c_lines)
                if status_msg:
                    ok, msg = status_msg
                    lines.append(f'  {GREEN if ok else RED}{BOLD}■ {msg}{RESET}')

            elif focus[0] == 'service':
                r_obj = next((r for r in telemetry['services'] if r['id'] == focus[1]), None)
                if r_obj is None:
                    focus = None
                    l2_act = None
                    continue
                f_lines, f_sel = render_focused_service_view(
                    r_obj, layout,
                    sub_idx=sub_idx, show_logs=show_logs, show_raw=show_raw,
                    l2_act=l2_act, checkpoint_btn=checkpoint_btn, show_action_info=show_action_info,
                    status_msg=status_msg, indent='  ',
                )
                selected_line_idx = len(lines) + f_sel
                lines.extend(f_lines)

            elif focus[0] == 'folder':
                st_svcs = [r for r in telemetry['services'] if r['stack'] == focus[1]]
                if not st_svcs:
                    focus = None
                    l2_act = None
                    continue
                agg = stack_aggregate(focus[1], st_svcs)
                f_lines, f_sel = render_focused_stack_view(
                    agg, layout,
                    sub_idx=sub_idx, l2_act=l2_act, checkpoint_btn=checkpoint_btn,
                    show_action_info=show_action_info, status_msg=status_msg, indent='  ',
                )
                selected_line_idx = len(lines) + f_sel
                lines.extend(f_lines)

            elif focus[0] == 'update_all':
                outdated = [r for r in telemetry['services'] if r['status_code'] in ('update', 'restart')]
                if not outdated:
                    focus = None
                    l2_act = None
                    continue
                f_lines, f_sel = render_update_all_checkpoint_view(
                    outdated, focus[1], layout,
                    checkpoint_btn=checkpoint_btn, show_action_info=show_action_info, indent='  ',
                )
                selected_line_idx = len(lines) + f_sel
                lines.extend(f_lines)

            elif focus[0] == 'hygiene':
                f_lines, f_sel = render_hygiene_view(
                    telemetry.get('hygiene') or {}, layout,
                    sub_idx=sub_idx, l2_act=l2_act, checkpoint_btn=checkpoint_btn,
                    show_action_info=show_action_info, status_msg=status_msg,
                    interactive=True, indent='  ',
                )
                selected_line_idx = len(lines) + f_sel
                lines.extend(f_lines)

            elif focus[0] == 'failures':
                if not last_failures:
                    focus = None
                    continue
                f_lines, f_sel = render_failure_report_view(last_failures, layout, indent='  ')
                selected_line_idx = len(lines) + f_sel
                lines.extend(f_lines)

            lines.append(
                f'  {GREEN}■ CURRENT{RESET} {DARK_GRAY}·{RESET} '
                f'{YELLOW}■ UPDATE{RESET} {DARK_GRAY}·{RESET} '
                f'{CYAN}■ RESTART{RESET} {DARK_GRAY}·{RESET} '
                f'{BLUE}■ PINNED{RESET} {DARK_GRAY}·{RESET} '
                f'{GRAY}○ MISSING{RESET} {DARK_GRAY}·{RESET} '
                f'{RED}■ ERROR{RESET}   '
                f'{DARK_GRAY}│{RESET}  {GRAY}Checked: {telemetry["updated_at"]} ({telemetry["platform"]}){RESET}'
            )

            avail_rows = max(6, term_rows - 1)
            page_step = max(5, avail_rows - 8)
            half_step = max(3, page_step // 2)
            if recenter_pending:
                scroll_offset = recenter_scroll(selected_line_idx, len(lines), avail_rows, recenter_cycle - 1)
                recenter_pending = False
            else:
                if selected_line_idx < scroll_offset + 2:
                    scroll_offset = max(0, selected_line_idx - 2)
                elif selected_line_idx >= scroll_offset + avail_rows - 4:
                    scroll_offset = max(0, selected_line_idx - avail_rows + 5)
                scroll_offset = max(0, min(scroll_offset, max(0, len(lines) - avail_rows)))

            visible = lines[scroll_offset:scroll_offset + avail_rows]
            buf = ['\033[2J\033[H' if force_clear else '\033[H']
            force_clear = False
            for ln in visible:
                buf.append(f'{ln}\033[K\r\n')
            buf.append('\033[J')
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

            # Step 3b: Poll next keypress while pulsing the bottom-right marker
            marker_pos = find_ncrush_marker(visible)
            braille_pos = find_ncrush_braille(visible)
            key = read_key_pulsed(timeout=0.5, marker_pos=marker_pos, term_size=(term_cols, term_rows), braille_pos=braille_pos)
            if key is None or key == 'RESIZE':
                continue
            if key == 'CTRL_C':
                break
            if key == 'CTRL_L':
                recenter_cycle = (recenter_cycle + 1) if recenter_cycle else 1
                recenter_pending = True
                force_clear = True
                continue
            recenter_cycle = 0

            if show_help:
                if key in ('?', 'ESC', 'ENTER', 'SPACE', 'q', 'Q', 'b', 'BACKSPACE'):
                    show_help = False
                continue

            in_checkpoint = (l2_act is not None) or (focus is not None and focus[0] == 'update_all')
            if key == '?' and not in_checkpoint:
                show_help = True
                continue

            # Step 3c: Dispatch input by active drill-down view depth
            # ==================================================================
            # FAILURE DIAGNOSIS REPORT
            # ==================================================================
            if focus is not None and focus[0] == 'failures':
                if key in ('ENTER', 'SPACE', 'ESC', 'BACKSPACE', 'LEFT', 'q', 'Q', 'f', 'F'):
                    focus = None
                    scroll_offset = 0
                elif key in ('UP', 'k', 'CTRL_P'):
                    scroll_offset = max(0, scroll_offset - 2)
                elif key in ('DOWN', 'j', 'CTRL_N'):
                    scroll_offset += 2
                elif key in ('PGUP', 'V', 'ALT_V', 'CTRL_B'):
                    scroll_offset = max(0, scroll_offset - page_step)
                elif key in ('PGDN', 'v', 'CTRL_V', 'CTRL_F'):
                    scroll_offset += page_step
                elif key in ('HOME', 'g', '<'):
                    scroll_offset = 0
                elif key in ('END', 'G', '>'):
                    scroll_offset = max(0, len(lines) - avail_rows)
                continue

            # ==================================================================
            # UPDATE ALL CHECKPOINT
            # ==================================================================
            if focus is not None and focus[0] == 'update_all':
                outdated = [r for r in telemetry['services'] if r['status_code'] in ('update', 'restart')]
                if key in ('LEFT', 'UP', 'h', 'k'):
                    checkpoint_btn = (checkpoint_btn - 1) % 3
                elif key in ('RIGHT', 'DOWN', 'l', 'j', '\t'):
                    checkpoint_btn = (checkpoint_btn + 1) % 3
                elif key in ('m', 'M'):
                    new_mode = 'update_all_pull' if focus[1] == 'update_all_smart' else 'update_all_smart'
                    focus = ('update_all', new_mode)
                elif key in ('n', 'N', 'ESC', 'BACKSPACE', 'q'):
                    focus = None
                elif key in ('i', 'I', '?'):
                    show_action_info = not show_action_info
                elif key in ('y', 'Y') or (key in ('ENTER', 'SPACE') and checkpoint_btn == 0):
                    meta = build_action_steps_and_meta(focus[1], outdated)
                    ok, msg, fail_recs, _ = run_streaming_steps(meta['steps'], meta['title'], layout)
                    def _refresh_batch(on_progress=None):
                        """Input: on_progress -> Objective: Refresh batch-updated services (0-80%) then Docker storage hygiene (85-100%) -> Output: None."""
                        def _sub(pct=None, detail=None, done=None, total=None):
                            """Input: pct/detail/done/total -> Objective: Scale service refresh progress into [0, 80]% for outer spinner -> Output: None."""
                            if on_progress:
                                p = int(round((done / total) * 80)) if (done is not None and total) else (int(pct * 0.8) if pct is not None else None)
                                on_progress(pct=p, detail=detail)
                        refresh_services(telemetry, meta['refresh_ids'], on_progress=_sub)
                        if on_progress:
                            on_progress(pct=85, detail='docker /system/df')
                        telemetry['hygiene'] = collect_docker_hygiene()
                        if on_progress:
                            on_progress(pct=100, detail='done')
                    run_busy(f'Refreshing {len(meta["refresh_ids"])} updated service(s)', _refresh_batch)
                    status_msg = (ok, msg)
                    last_failures = fail_recs
                    focus = ('failures', None) if fail_recs else None
                    scroll_offset = 0
                elif key in ('ENTER', 'SPACE') and checkpoint_btn == 1:
                    focus = None
                elif key in ('ENTER', 'SPACE') and checkpoint_btn == 2:
                    show_action_info = not show_action_info
                continue

            # ==================================================================
            # LEVEL 2: Action Checkpoint (Service, Stack, or Hygiene)
            # ==================================================================
            if l2_act is not None and focus is not None:
                if focus[0] == 'service':
                    target_obj = next((r for r in telemetry['services'] if r['id'] == focus[1]), None)
                elif focus[0] == 'hygiene':
                    target_obj = telemetry.get('hygiene') or {}
                else:
                    target_obj = stack_aggregate(focus[1], [r for r in telemetry['services'] if r['stack'] == focus[1]])
                if key in ('LEFT', 'UP', 'h', 'k'):
                    checkpoint_btn = (checkpoint_btn - 1) % 3
                elif key in ('RIGHT', 'DOWN', 'l', 'j', '\t'):
                    checkpoint_btn = (checkpoint_btn + 1) % 3
                elif key in ('n', 'N', 'ESC', 'BACKSPACE', 'q'):
                    l2_act = None
                elif key in ('i', 'I', '?'):
                    show_action_info = not show_action_info
                elif key in ('y', 'Y') or (key in ('ENTER', 'SPACE') and checkpoint_btn == 0):
                    if focus[0] == 'hygiene':
                        meta = build_hygiene_action_meta(l2_act, target_obj)
                    else:
                        meta = build_action_steps_and_meta(l2_act, target_obj)
                    ok, msg, fail_recs, _ = run_streaming_steps(meta['steps'], meta['title'], layout)
                    if focus[0] == 'hygiene':
                        telemetry['hygiene'] = run_busy('Refreshing Docker storage', collect_docker_hygiene)
                    else:
                        def _refresh_l2(on_progress=None):
                            """Input: on_progress -> Objective: Refresh acted-on service/stack (0-80%) then Docker storage hygiene (85-100%) -> Output: None."""
                            def _sub(pct=None, detail=None, done=None, total=None):
                                """Input: pct/detail/done/total -> Objective: Scale service refresh progress into [0, 80]% for outer spinner -> Output: None."""
                                if on_progress:
                                    p = int(round((done / total) * 80)) if (done is not None and total) else (int(pct * 0.8) if pct is not None else None)
                                    on_progress(pct=p, detail=detail)
                            refresh_services(telemetry, meta['refresh_ids'], on_progress=_sub)
                            if on_progress:
                                on_progress(pct=85, detail='docker /system/df')
                            telemetry['hygiene'] = collect_docker_hygiene()
                            if on_progress:
                                on_progress(pct=100, detail='done')
                        run_busy('Refreshing container & upstream status', _refresh_l2)
                    status_msg = (ok, msg)
                    last_failures = fail_recs
                    l2_act = None
                    if fail_recs:
                        focus = ('failures', None)
                        scroll_offset = 0
                elif key in ('ENTER', 'SPACE') and checkpoint_btn == 1:
                    l2_act = None
                elif key in ('ENTER', 'SPACE') and checkpoint_btn == 2:
                    show_action_info = not show_action_info
                continue

            # ==================================================================
            # LEVEL 1: Focused Service or Focused Stack
            # ==================================================================
            if focus is not None and focus[0] == 'service':
                r_obj = next((r for r in telemetry['services'] if r['id'] == focus[1]), None)
                actions = get_service_actions(r_obj)
                if key in ('ESC', 'BACKSPACE', 'LEFT', 'h', 'q', 'b'):
                    focus = None; show_logs = False; show_raw = False; status_msg = None; scroll_offset = 0
                elif key in ('UP', 'k', 'CTRL_P'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j', 'CTRL_N'):
                    sub_idx = (sub_idx + 1) % len(actions)
                elif key in ('HOME', 'g', '<'):
                    sub_idx = 0
                elif key in ('END', 'G', '>'):
                    sub_idx = len(actions) - 1
                elif key in ('p', 'u', 's', 'l', 'i', 'r', 'ENTER', 'SPACE', 'RIGHT'):
                    hmap = {'p': 'pull', 'u': 'pull_up', 's': 'restart', 'l': 'toggle_logs', 'i': 'toggle_raw', 'r': 'recheck'}
                    valid_acts = {a[0] for a in actions}
                    act_k = hmap[key] if key in hmap else actions[sub_idx][0]
                    if act_k not in valid_acts:
                        continue
                    if act_k == 'back':
                        focus = None; show_logs = False; show_raw = False; status_msg = None; scroll_offset = 0
                    elif act_k == 'toggle_logs':
                        show_logs = not show_logs
                    elif act_k == 'toggle_raw':
                        show_raw = not show_raw
                    elif act_k == 'recheck':
                        run_busy(f'Re-checking {focus[1]}', refresh_services, telemetry, [focus[1]])
                        status_msg = (True, f'Refreshed upstream status for {focus[1]}.')
                    else:
                        l2_act = act_k; checkpoint_btn = 2; show_action_info = True
                continue

            if focus is not None and focus[0] == 'folder':
                agg = stack_aggregate(focus[1], [r for r in telemetry['services'] if r['stack'] == focus[1]])
                actions = get_stack_actions(agg)
                if key in ('ESC', 'BACKSPACE', 'LEFT', 'h', 'q', 'b'):
                    focus = None; status_msg = None; scroll_offset = 0
                elif key in ('UP', 'k', 'CTRL_P'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j', 'CTRL_N'):
                    sub_idx = (sub_idx + 1) % len(actions)
                elif key in ('HOME', 'g', '<'):
                    sub_idx = 0
                elif key in ('END', 'G', '>'):
                    sub_idx = len(actions) - 1
                elif key in ('p', 'u', 'r', 'ENTER', 'SPACE', 'RIGHT'):
                    hmap = {'p': 'stack_pull', 'u': 'stack_update', 'r': 'stack_recheck'}
                    valid_acts = {a[0] for a in actions}
                    act_k = hmap[key] if key in hmap else actions[sub_idx][0]
                    if act_k not in valid_acts:
                        continue
                    if act_k == 'back':
                        focus = None; status_msg = None; scroll_offset = 0
                    elif act_k == 'stack_recheck':
                        run_busy(f'Re-checking {focus[1]}/', refresh_services, telemetry, [s['id'] for s in agg['services']])
                        status_msg = (True, f'Refreshed upstream status for {focus[1]}/.')
                    else:
                        l2_act = act_k; checkpoint_btn = 2; show_action_info = True
                continue

            if focus is not None and focus[0] == 'hygiene':
                hyg_obj = telemetry.get('hygiene') or {}
                actions = get_hygiene_actions(hyg_obj)
                if key in ('ESC', 'BACKSPACE', 'LEFT', 'h', 'q'):
                    focus = None; status_msg = None; scroll_offset = 0
                elif key in ('UP', 'k', 'CTRL_P'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j', 'CTRL_N'):
                    sub_idx = (sub_idx + 1) % len(actions)
                elif key in ('HOME', 'g', '<'):
                    sub_idx = 0
                elif key in ('END', 'G', '>'):
                    sub_idx = len(actions) - 1
                elif key in ('d', 'i', 'b', 'x', 'v', 'r', 'ENTER', 'SPACE', 'RIGHT'):
                    hmap = {
                        'd': 'prune_dangling',
                        'i': 'prune_unused_images',
                        'b': 'prune_build_cache',
                        'x': 'prune_safe_all',
                        'v': 'prune_volumes',
                        'r': 'hygiene_refresh',
                    }
                    act_k = hmap[key] if key in hmap else actions[sub_idx][0]
                    if act_k == 'back':
                        focus = None; status_msg = None; scroll_offset = 0
                    elif act_k == 'hygiene_refresh':
                        telemetry['hygiene'] = run_busy('Refreshing Docker storage', collect_docker_hygiene)
                        status_msg = (True, 'Refreshed Docker storage telemetry.')
                    else:
                        l2_act = act_k; checkpoint_btn = 2; show_action_info = True
                continue

            # ==================================================================
            # LEVEL 0: Overview
            # ==================================================================
            if key in ('q', 'Q', 'ESC'):
                break
            elif key in ('UP', 'k', 'CTRL_P') and entries:
                cursor_idx = (cursor_idx - 1) % len(entries)
            elif key in ('DOWN', 'j', 'CTRL_N') and entries:
                cursor_idx = (cursor_idx + 1) % len(entries)
            elif key in ('PGUP', 'V', 'ALT_V', 'CTRL_B') and entries:
                cursor_idx = max(0, cursor_idx - page_step)
            elif key in ('PGDN', 'v', 'CTRL_V', 'CTRL_F') and entries:
                cursor_idx = min(len(entries) - 1, cursor_idx + page_step)
            elif key == 'CTRL_U' and entries:
                cursor_idx = max(0, cursor_idx - half_step)
            elif key in ('d', 'CTRL_D') and entries:
                cursor_idx = min(len(entries) - 1, cursor_idx + half_step)
            elif key in ('HOME', 'g', '<') and entries:
                cursor_idx = 0
            elif key in ('END', 'G', '>') and entries:
                cursor_idx = len(entries) - 1
            elif key in ('u', 'U'):
                updates_only = not updates_only
                cursor_idx = 0; scroll_offset = 0
            elif key in ('f', 'F'):
                if last_failures:
                    focus = ('failures', None); scroll_offset = 0
                else:
                    status_msg = (True, 'No failures recorded in this session.')
            elif key in ('a', 'A'):
                outdated = [r for r in telemetry['services'] if r['status_code'] in ('update', 'restart')]
                if outdated:
                    focus = ('update_all', 'update_all_smart')
                    checkpoint_btn = 2; show_action_info = True; status_msg = None; scroll_offset = 0
                else:
                    status_msg = (True, 'All containers are already up to date.')
            elif key in ('c', 'C'):
                focus = ('hygiene', None)
                sub_idx = 0; l2_act = None; status_msg = None; scroll_offset = 0
            elif key in ('r', 'R'):
                telemetry = run_busy(
                    f'Rescanning {len(telemetry["services"])} services',
                    collect_all,
                    telemetry.get('root_dir'),
                    workers=workers,
                    host_wide=bool(telemetry.get('host_wide')),
                )
                status_msg = (True, f'Rescanned {len(telemetry["services"])} services.')
            elif entries and 0 <= cursor_idx < len(entries):
                etype, eobj, _ = entries[cursor_idx]
                if etype == 'folder':
                    sname = eobj['stack']
                    if key == 'SPACE':
                        if sname in collapsed_stacks: collapsed_stacks.remove(sname)
                        else: collapsed_stacks.add(sname)
                    elif key in ('LEFT', 'h'):
                        collapsed_stacks.add(sname)
                    elif key in ('RIGHT', 'l'):
                        collapsed_stacks.discard(sname)
                    elif key == 'ENTER':
                        focus = ('folder', sname); sub_idx = 0; status_msg = None; scroll_offset = 0
                elif etype == 'service' and key in ('ENTER', 'SPACE', 'RIGHT', 'l'):
                    focus = ('service', eobj['id'])
                    sub_idx = 0; show_logs = False; show_raw = False; status_msg = None; scroll_offset = 0
                elif etype == 'update_all':
                    if key in ('ENTER', 'SPACE', 'RIGHT') and eobj:
                        focus = ('update_all', 'update_all_smart')
                        checkpoint_btn = 2; show_action_info = True; status_msg = None; scroll_offset = 0
                    elif key in ('p', 'P') and eobj:
                        focus = ('update_all', 'update_all_pull')
                        checkpoint_btn = 2; show_action_info = True; status_msg = None; scroll_offset = 0
                elif etype == 'hygiene':
                    if key in ('ENTER', 'SPACE', 'RIGHT', 'l'):
                        focus = ('hygiene', None)
                        sub_idx = 0; l2_act = None; status_msg = None; scroll_offset = 0

    # ------------------------------------------------------------------
    # Step 4: Restore normal terminal buffer and print static summary
    # ------------------------------------------------------------------
    finally:
        cleanup_term()

    render_static(telemetry, updates_only=updates_only)


################################################################################
# CLI Entrypoint
################################################################################

def main():
    """
    Input:
      - Parameters: None (parses sys.argv[1:] via argparse).
      - External Sources:
          * Command-line arguments: sys.argv.
          * Current working directory: Path.cwd().
          * Terminal streams & theme: sys.stdin, sys.stdout, sys.stderr,
            apply_ncrush_theme().
          * Local Docker Engine & upstream registries via
            collect_docker_hygiene() and collect_all().
          * Module constant VERSION.

    Objective:
      CLI entrypoint for dockver supporting interactive TUI, static CLI (-s),
      JSON (--json), updates-only (-u), host-wide (-A/--all), explicit path
      scoping, and standalone Docker storage hygiene (--hygiene).
      Processing rules:
        1. Parse CLI arguments and auto-detect terminal light/dark theme unless
           --json is set.
        2. Handle standalone --hygiene mode immediately (JSON or static card).
        3. Resolve discovery scope: -A -> host-wide; explicit path -> validate
           directory (exit 1 if missing); omitted -> local if has_local_compose()
           else automatic host-wide discovery.
        4. Run collect_all() under run_with_spinner(), exit 1 with a clear
           stderr warning if zero services/containers are found, and dispatch
           to JSON, render_static(), or run_interactive().

    Output:
      - Return (None): Returns normally (exit code 0) on success; invokes
        sys.exit(1) when target directory does not exist or zero services are
        found, or sys.exit(2) via argparse on invalid CLI options.
      - Side Effects: Writes JSON, static tables, interactive TUI, or stderr
        error diagnostics; performs Docker/registry inspection and optional
        user-confirmed Docker mutations in interactive mode.

    Example Output:
      None  # prints static table, JSON array, or launches interactive TUI (exit 0)
    """
    # ------------------------------------------------------------------
    # Step 1: Parse CLI arguments and apply adaptive terminal theme
    # ------------------------------------------------------------------
    parser = argparse.ArgumentParser(
        prog='dockver',
        description='Docker Compose Local vs Upstream Version Checker (ncrush UIUX TUI/CLI)',
    )
    parser.add_argument('path', nargs='?', default=None, help='Docker stacks directory (omit to auto-discover current dir or host-wide)')
    parser.add_argument('-A', '--all', dest='all_host', action='store_true', help='Discover all Docker stacks & containers host-wide regardless of current directory')
    parser.add_argument('-s', '--static', action='store_true', help='Print static table and exit (auto-enabled when piped)')
    parser.add_argument('-u', '--updates-only', action='store_true', help='Only show services with updates/restarts/errors')
    parser.add_argument('--hygiene', action='store_true', help='Inspect Docker storage, stale images, volumes, and build cache only')
    parser.add_argument('-z', '--zero-trust', dest='zero_trust', action='store_true', help='Run read-only Docker container Zero Trust workload audit')
    parser.add_argument('--json', action='store_true', help='Output raw JSON')
    parser.add_argument('-w', '--workers', type=int, default=8, help='Parallel registry queries (default: 8)')
    parser.add_argument('-v', '--version', action='version', version=f'dockver v{VERSION}')
    args = parser.parse_args()

    if not args.json:
        apply_ncrush_theme()

    # ------------------------------------------------------------------
    # Step 2: Handle standalone --zero-trust and --hygiene audit modes
    # ------------------------------------------------------------------
    if args.zero_trust:
        zt = run_with_spinner(
            'Auditing Docker Zero Trust',
            collect_docker_zero_trust,
            clear_screen=False,
            enabled=not args.json,
            progress=True,
        )
        if args.json:
            print(json.dumps(zt, indent=2))
            return
        render_zero_trust_static(zt)
        return

    if args.hygiene:
        hyg = run_with_spinner(
            'Scanning Docker storage',
            collect_docker_hygiene,
            clear_screen=False,
            enabled=not args.json,
            progress=True,
        )
        if args.json:
            print(json.dumps(hyg, indent=2))
            return
        render_hygiene_static(hyg)
        return

    # ------------------------------------------------------------------
    # Step 3: Resolve Compose discovery scope (explicit, local, or host-wide)
    # ------------------------------------------------------------------
    if args.all_host:
        host_wide = True
        root_dir = None
    elif args.path is not None:
        root_dir = Path(args.path).resolve()
        if not root_dir.is_dir():
            print(f'{RED}ERROR: Directory not found: {root_dir}{RESET}', file=sys.stderr)
            sys.exit(1)
        host_wide = False
    else:
        cwd = Path.cwd().resolve()
        if has_local_compose(cwd):
            root_dir = cwd
            host_wide = False
        else:
            root_dir = None
            host_wide = True

    # ------------------------------------------------------------------
    # Step 4: Collect telemetry and dispatch to JSON, static, or TUI mode
    # ------------------------------------------------------------------
    static_mode = args.static or args.json or not sys.stdin.isatty() or not sys.stdout.isatty()

    telemetry = run_with_spinner(
        'Scanning Docker stacks',
        collect_all,
        root_dir,
        workers=args.workers,
        host_wide=host_wide,
        clear_screen=False,
        enabled=not args.json,
        progress=True,
    )

    if not telemetry['services']:
        if host_wide:
            print(f'{YELLOW}No Docker containers or compose stacks found on this host.{RESET}', file=sys.stderr)
        else:
            print(f'{YELLOW}No compose files found in {root_dir}{RESET}', file=sys.stderr)
        sys.exit(1)

    if args.json:
        clean = [
            {
                'id': r['id'],
                'stack': r['stack'],
                'service': r['service'],
                'image': r['image'],
                'state': r.get('state_text'),
                'local': r.get('local_short'),
                'local_date': r.get('local', {}).get('created'),
                'upstream': r.get('upstream_short'),
                'upstream_date': r.get('upstream', {}).get('created'),
                'status': r.get('status_code'),
            }
            for r in telemetry['services']
        ]
        print(json.dumps(clean, indent=2))
        return

    if static_mode:
        render_static(telemetry, updates_only=args.updates_only)
    else:
        run_interactive(telemetry, updates_only=args.updates_only, workers=args.workers)


if __name__ == '__main__':
    main()
