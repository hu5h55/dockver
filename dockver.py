#!/usr/bin/env python3
################################################################################
# dockver — Docker Compose Local vs Upstream Version TUI/CLI (ncrush UIUX)
# Version: 2.6.1
################################################################################

VERSION = "2.6.1"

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
    """True when terminal supports 24-bit SGR (38;2;r;g;b); False on macOS Terminal.app / 256-color TTYs."""
    if os.environ.get('TERM_PROGRAM') == 'Apple_Terminal' or os.environ.get('TERM', '') in ('', 'dumb'):
        return False
    ct = os.environ.get('COLORTERM', '').lower()
    if ct in ('truecolor', '24bit'):
        return True
    return os.environ.get('TERM_PROGRAM', '') in (
        'iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'Alacritty', 'kitty', 'Hyper',
    )


def _parse_osc11_lum(resp: str):
    m = re.search(r'rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', resp)
    if not m:
        return None
    r, g, b = (int(ch, 16) / max(1, (16 ** len(ch)) - 1) for ch in m.groups())
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def detect_terminal_theme(timeout: float = 0.12) -> str:
    """Auto-detect light vs dark via NCRUSH_THEME, live OSC 11 (tmux/screen aware), and COLORFGBG."""
    forced = os.environ.get('NCRUSH_THEME', '').strip().lower()
    if forced in ('dark', 'light'):
        return forced

    term = os.environ.get('TERM', '')
    in_screen = bool(os.environ.get('STY')) or term.startswith('screen')
    in_tmux = bool(os.environ.get('TMUX'))
    eff_timeout = min(timeout, 0.04) if in_tmux else timeout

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
                pass
            finally:
                if old is not None:
                    try:
                        termios.tcsetattr(in_fd, termios.TCSANOW, old)
                    except Exception:
                        pass
                if close_fd:
                    try:
                        os.close(in_fd)
                    except OSError:
                        pass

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
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    if ea in ('W', 'F'):
        return 2
    return 1


def vis_len(s: str) -> int:
    plain = ANSI_RE.sub('', s)
    return sum(char_width(c) for c in plain)


def truncate_ansi(text: str, max_w: int) -> str:
    """Safely truncate an ANSI-styled string to at most max_w terminal cells."""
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


def ncrush_sig(t: float = None, animated: bool = True, truecolor: bool = None) -> str:
    """Signature ncrush bottom-right ⬡/⬢ marker (border-toned nhex.c sigmoid pulse; 24-bit or 256-color)."""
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
    if sig and len(chars) >= 3 and chars[-2] == fill_ch:
        body = f'{"".join(chars[:-2])}{RESET}{ncrush_sig(animated=sig_animated)}{col}{chars[-1]}'
    else:
        body = ''.join(chars)
    return f'{indent}{col}{left_ch}{body}{right_ch}{RESET}'


def find_ncrush_marker(visible_lines: list):
    """Return 1-based (row, col) of the last visible ⬡/⬢ border marker, or None."""
    for r_idx in range(len(visible_lines) - 1, -1, -1):
        plain = ANSI_RE.sub('', visible_lines[r_idx])
        for ch in ('⬡', '⬢'):
            pos = plain.rfind(ch)
            if pos != -1:
                return (r_idx + 1, sum(char_width(c) for c in plain[:pos]) + 1)
    return None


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
    """Run blocking `fn(*args, **kwargs)` with a live Braille spinner, percentage bar & active phase."""
    if not enabled or not sys.stdout.isatty():
        return fn(*args, **kwargs)

    if color is None:
        color = CYAN

    state = {'pct': None, 'detail': ''}
    state_lock = threading.Lock()
    result, err = [None], [None]
    finished = threading.Event()

    def _report(pct=None, detail=None, done=None, total=None):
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
        try:
            result[0] = fn(*args, **call_kwargs)
        except BaseException as exc:
            err[0] = exc
        finally:
            finished.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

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

    if err[0] is not None:
        raise err[0]
    return result[0]


def render_full_span_row(text: str, total_inner_w: int, col=None, indent='  ', bg: str = '') -> str:
    if col is None:
        col = DARK_GRAY
    content_w = max(0, total_inner_w - 2)
    padded = pad_cell(text, content_w, 'left', bg=bg)
    return f'{indent}{col}│{RESET}{bg} {padded} {RESET if bg else ""}{col}│{RESET}'


def render_grid_row(cells, widths, aligns=None, col=None, indent='  ', selected: bool = False) -> str:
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
    def repl(m):
        var, default = m.group(1), m.group(2)
        if var in env and env[var] != '':
            return env[var]
        return default if default is not None else m.group(0)
    return ENV_VAR_RE.sub(repl, val)


def _parse_compose_dir(sdir: Path, compose_file: Path = None, stack_name: str = None) -> list:
    """Parse a single Compose directory into normalized service item dicts."""
    if compose_file is None:
        compose_file = next((sdir / c for c in COMPOSE_CANDIDATES if (sdir / c).is_file()), None)
    if compose_file is None or not compose_file.is_file():
        return []
    sname = stack_name or sdir.name
    env = load_dotenv(sdir)
    try:
        data = yaml.safe_load(compose_file.read_text(encoding='utf-8', errors='ignore')) or {}
    except Exception as e:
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
    """Fast check whether root_dir (or any direct non-hidden child) contains a Compose file."""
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
    Host-wide Docker discovery (Option 1: Docker Engine labels + sibling Compose folders + standalone containers).
    Returns: (items: list[dict], discovered_roots: list[Path])
    """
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

    # Option 1: scan sibling directories of discovered compose stack parents (catches `down` stacks too!)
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

    # Disambiguate if two stacks under different roots share the exact same folder name
    name_counts = {}
    for sdir in stack_map:
        name_counts[sdir.name] = name_counts.get(sdir.name, 0) + 1

    items = []
    for sdir in sorted(stack_map.keys(), key=lambda p: (p.name.lower(), str(p))):
        sname = f'{sdir.parent.name}/{sdir.name}' if name_counts.get(sdir.name, 0) > 1 else sdir.name
        items.extend(_parse_compose_dir(sdir, compose_file=stack_map[sdir], stack_name=sname))

    # Track which Docker Engine containers are already represented by a Compose service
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

    # Append standalone `docker run` containers (or compose containers whose file no longer exists on disk)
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
    if not iso_str:
        return ''
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', str(iso_str))
    if not m:
        return ''
    return f'{m.group(1)}-{m.group(2)}-{m.group(3)}'


def fmt_size(num_bytes: int) -> str:
    if not num_bytes or num_bytes <= 0:
        return '-'
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if num_bytes < 1024.0:
            return f'{num_bytes:.1f} {unit}' if unit in ('GB', 'TB') else f'{int(round(num_bytes))} {unit}'
        num_bytes /= 1024.0
    return f'{num_bytes:.1f} PB'


def short_sha(digest: str, length: int = 10) -> str:
    if not digest:
        return ''
    if '@' in digest:
        digest = digest.split('@', 1)[1]
    if digest.startswith('sha256:'):
        digest = digest[7:]
    return digest[:length]


def get_running_containers() -> dict:
    r = subprocess.run(['docker', 'ps', '-a', '--format', '{{.ID}}'], capture_output=True, text=True, timeout=15)
    ids = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    if not ids:
        return {'by_name': {}, 'by_compose': {}, 'all': []}

    r2 = subprocess.run(['docker', 'inspect'] + ids, capture_output=True, text=True, timeout=20)
    if r2.returncode != 0:
        return {'by_name': {}, 'by_compose': {}, 'all': []}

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
    """Query Docker Hub public web metadata API (zero pull quota, immune to 429)."""
    url = f'https://hub.docker.com/v2/repositories/{ns}/{repo}/tags/{tag}'
    req = urllib.request.Request(url, headers={'User-Agent': f'dockver/{VERSION}'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='ignore'))
    except urllib.error.HTTPError as e:
        return {'ok': False, 'error': f'hub HTTP {e.code}', 'digests': set(), 'labels': {}}
    except Exception as e:
        return {'ok': False, 'error': f'hub err: {str(e)[:24]}', 'digests': set(), 'labels': {}}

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
    """Best-effort fetch of upstream OCI labels + created date."""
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
    if ver:
        return ver
    s = short_sha(digest, 10)
    if s and dt:
        return f'{s} ({dt[2:]})'
    return s or dt or '-'


def check_item(item: dict, containers: dict, plat: str, upstream_cache: dict = None) -> dict:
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
    try:
        v = int(ts)
        if v > 0:
            return datetime.fromtimestamp(v).strftime('%Y-%m-%d')
    except Exception:
        pass
    return '-'


def parse_docker_df(data: dict, volumes_skipped: bool = False) -> dict:
    """Parse Docker Engine GET /system/df payload (modern ImageUsage or legacy keys)."""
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

    # Containers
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

    # Volumes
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

    # Build cache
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
    """Query Docker Engine /system/df over unix socket with fast fallback if volume scan times out."""
    if not os.access(DOCKER_SOCK, os.R_OK):
        return {'ok': False, 'error': f'Cannot access {DOCKER_SOCK}'}

    def _query(path: str, t: float):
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
                pass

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
            return {'ok': False, 'error': f'Docker df timeout: {e2}'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def collect_all(root_dir: Path = None, workers: int = 8, on_progress=None, host_wide: bool = False) -> dict:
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
    """Fast refresh for one or more service IDs."""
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
    prefix = stack.lower() + '-'
    if service.lower().startswith(prefix) and len(service) > len(prefix):
        return service[len(prefix):]
    return service


def service_label(r: dict) -> str:
    st, sv = r['stack'], r['service']
    if st == '(standalone)' or st.lower() == sv.lower():
        return sv
    return f'{st}/{short_child_name(st, sv)}'


def group_stacks(services: list) -> list:
    """Group services by stack preserving order -> list of (stack_name, [svc, ...])."""
    groups = OrderedDict()
    for r in services:
        groups.setdefault(r['stack'], []).append(r)
    return list(groups.items())


def stack_aggregate(stack_name: str, svcs: list) -> dict:
    up_cnt = sum(1 for r in svcs if r.get('state_code') == 'up')
    upd_cnt = sum(1 for r in svcs if r['status_code'] == 'update')
    rst_cnt = sum(1 for r in svcs if r['status_code'] == 'restart')
    err_cnt = sum(1 for r in svcs if r['status_code'] == 'error')
    pin_cnt = sum(1 for r in svcs if r['status_code'] == 'pinned')
    cur_cnt = sum(1 for r in svcs if r['status_code'] == 'current')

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
    Build ordered list of rows for Level 0 Overview:
      - ('service', svc_obj, {'tree': None | 'mid' | 'last'})
      - ('folder', stack_agg_dict, {'collapsed': bool})
      - ('update_all', outdated_list, {})   (interactive only, pinned at bottom)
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
    def __init__(self, sock_path: str, timeout: float = 300):
        super().__init__('localhost', timeout=timeout)
        self.sock_path = sock_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.sock_path)
        self.sock = sock


def get_registry_auth_header(image_ref: str):
    """
    Read basic auth from ~/.docker/config.json if present for image's registry.
    Returns (header_b64_or_None, use_cli_fallback_bool).
    """
    cfg_path = os.path.expanduser('~/.docker/config.json')
    if not os.path.isfile(cfg_path):
        return None, False
    try:
        cfg = json.loads(Path(cfg_path).read_text(encoding='utf-8', errors='ignore'))
    except Exception:
        return None, False

    if cfg.get('credsStore') or cfg.get('credHelpers'):
        # External credential helper configured — defer auth to docker CLI if needed
        return None, False

    auths = cfg.get('auths') or {}
    if not auths:
        return None, False

    # Identify registry host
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
        return None, False


def split_image_tag(image_ref: str):
    """Split image_ref into (fromImage, tag) for Docker Engine /images/create API."""
    if '@sha256:' in image_ref:
        return image_ref, ''
    last_slash = image_ref.rfind('/')
    last_colon = image_ref.rfind(':')
    if last_colon > last_slash:
        return image_ref[:last_colon], image_ref[last_colon + 1:]
    return image_ref, 'latest'


def fmt_rate(bps: float) -> str:
    if bps <= 0:
        return '0.0 MB/s'
    if bps >= 1024 * 1024:
        return f'{bps / (1024 * 1024):.1f} MB/s'
    if bps >= 1024:
        return f'{bps / 1024:.0f} KB/s'
    return f'{int(bps)} B/s'


def fmt_bytes_precise(b: int) -> str:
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
    pct = max(0.0, min(100.0, pct))
    filled = int(round((pct / 100.0) * width))
    return f'{CYAN}{"█" * filled}{DARK_GRAY}{"░" * (width - filled)}{RESET}'


def diagnose_error(err_text: str, image: str = '', compose_file: str = '') -> dict:
    """Classify a pull/compose failure into SOLVABLE / COMPOSE MISTAKE / TRANSIENT + exact fix."""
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
    s = raw.replace('\r', '\n').splitlines()
    text = s[-1] if s else ''
    return ANSI_RE.sub('', text).strip()


def run_streaming_steps(steps: list, title: str, layout: dict):
    """
    Execute pull (via /var/run/docker.sock JSON stream for real bytes/MB/s/progress bar)
    and compose up/restart steps while rendering a live mdamn-style execution card.

    Returns: (all_ok: bool, summary_msg: str, failure_records: list[dict], total_dl_bytes: int)
    """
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

    def draw(cur_idx: int, cur_elapsed: float, dl_info: dict = None):
        nonlocal spin_i
        with draw_lock:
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

            # Live Download Progress Meter (bytes, %, MB/s, layers)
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
        nonlocal total_session_bytes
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
            while not pull_done.wait(0.08):
                now_t = time.time()
                draw(idx, now_t - t0, make_dl_info(now_t))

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
            return False, str(e), 0, time.time() - t0
        finally:
            pull_done.set()
            ticker.join(timeout=0.5)
            try:
                conn.close()
            except Exception:
                pass

    def run_cli_step(idx: int, step: dict):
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
                pass
            elapsed = time.time() - t0
            draw(idx, elapsed, None)
            if rc == 0:
                return True, '', 0, elapsed
            err_summary = ' | '.join(step_lines[-3:]) if step_lines else f'exit code {rc}'
            return False, err_summary, 0, elapsed
        except Exception as e:
            return False, str(e), 0, time.time() - t0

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
    """Build Level 2 Action Checkpoint metadata & streaming steps for Docker cleanup actions."""
    dang_n = len(hyg.get('dangling_images') or [])
    unus_n = len(hyg.get('unused_images') or [])
    im_rec = fmt_bytes_precise(hyg.get('images_reclaimable', 0))
    dang_s = fmt_bytes_precise(hyg.get('dangling_bytes', 0))
    bc_s   = fmt_bytes_precise(hyg.get('build_cache_reclaimable', 0))
    vol_n  = hyg.get('volumes_unused', 0)
    vol_s  = fmt_bytes_precise(hyg.get('volumes_reclaimable', 0))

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
    """Build checkpoint metadata + deduplicated streaming step list with download size estimates."""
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

    # Stack folder actions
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

    # Global Update All actions (deduplicated pulls + skip up-d on pull failure!)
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
    c = r.get('container')
    if not c or not c.get('name'):
        return ['(No container exists for this service)']
    try:
        p = subprocess.run(['docker', 'logs', '--tail', str(tail), c['name']], capture_output=True, text=True, timeout=10)
        combined = (p.stdout or '') + (p.stderr or '')
        lines = [ln.rstrip() for ln in combined.splitlines() if ln.strip()]
        return lines[-tail:] if lines else ['(No log output)']
    except Exception as e:
        return [f'(Could not read logs: {e})']


################################################################################
# Layout & Rendering (1080p-friendly, <= 108 cols total, pixel-perfect alignment)
################################################################################

def status_badge(r: dict) -> str:
    sc = r['status_code']
    if sc == 'current':    return f'{GREEN}■ CURRENT{RESET}'
    if sc == 'update':     return f'{YELLOW}{BOLD}■ UPDATE{RESET}'
    if sc == 'restart':    return f'{CYAN}{BOLD}■ RESTART{RESET}'
    if sc == 'pinned':     return f'{BLUE}■ PINNED{RESET}'
    if sc == 'not_pulled': return f'{GRAY}○ MISSING{RESET}'
    return f'{RED}■ {r["status_text"][:8]}{RESET}'


def state_badge(r: dict) -> str:
    st = r.get('state_code', 'none')
    if st == 'up':   return f'{GREEN}● UP{RESET}'
    if st == 'down': return f'{GRAY}○ {r["state_text"][:6]}{RESET}'
    return f'{DARK_GRAY}· NONE{RESET}'


def compute_layout(term_cols: int) -> dict:
    target_outer = max(84, min(108, term_cols - 4))
    inner_w = target_outer - 2
    avail = inner_w - 14
    w_state  = 8
    w_status = 10
    rem = max(52, avail - w_state - w_status)
    w_svc = max(20, min(28, int(rem * 0.34)))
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

    # Interactive: bottom "Update All" + "Storage & Cleanup" action bars + 2-row Selected Preview Strip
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

    meta = build_action_steps_and_meta(mode, outdated)
    c_lines, c_off = render_checkpoint_block(meta, inner_w, checkpoint_btn, show_action_info, indent, extra_lines=extra)
    sel_line_idx = len(lines) + c_off
    lines.extend(c_lines)
    return lines, sel_line_idx


def render_failure_report_view(failures: list, layout: dict, indent: str = '  '):
    """Render an actionable failure diagnosis & solutions card (groups identical root causes)."""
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
    """Render Level 1 Docker Storage & Stale Image/Volume/Cache Hygiene card."""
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

    # Stale & Unused Images list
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
    term_cols = shutil.get_terminal_size((108, 36)).columns if sys.stdout.isatty() else 108
    layout = compute_layout(max(108, term_cols) if not sys.stdout.isatty() else term_cols)
    lines, _, _ = render_overview_card(telemetry, layout, updates_only=updates_only, interactive=False, indent=' ')
    print()
    for ln in lines:
        print(ln)
    print()


def render_hygiene_static(hyg: dict):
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
    ch = os.read(fd, 1).decode('utf-8', errors='ignore')
    if ch == '\x1b':
        rlist2, _, _ = select.select([fd], [], [], 0.04)
        if rlist2:
            ch2 = os.read(fd, 1).decode('utf-8', errors='ignore')
            if ch2 in ('[', 'O'):
                rlist3, _, _ = select.select([fd], [], [], 0.04)
                if rlist3:
                    ch3 = os.read(fd, 1).decode('utf-8', errors='ignore')
                    if ch3 == 'A': return 'UP'
                    if ch3 == 'B': return 'DOWN'
                    if ch3 == 'C': return 'RIGHT'
                    if ch3 == 'D': return 'LEFT'
                    if ch3 in ('5', '6'):
                        if select.select([fd], [], [], 0.02)[0]:
                            os.read(fd, 1)
                        return 'PGUP' if ch3 == '5' else 'PGDN'
        return 'ESC'
    if ch in ('\r', '\n'): return 'ENTER'
    if ch == ' ':          return 'SPACE'
    if ch in ('\x7f', '\x08'): return 'BACKSPACE'
    if ch == '\x03':       return 'CTRL_C'
    return ch


def read_key(timeout: float = 0.5):
    fd = sys.stdin.fileno()
    rlist, _, _ = select.select([fd], [], [], timeout)
    if not rlist:
        return None
    return _parse_key_from_fd(fd)


def read_key_pulsed(timeout: float = 0.5, marker_pos=None, term_size=None):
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
        if marker_pos is not None:
            r, c = marker_pos
            sys.stdout.write(f'\033[{r};{c}H{ncrush_sig(animated=True)}')
            sys.stdout.flush()


def build_breadcrumb(focus, l2_act):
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

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)

    def cleanup_term():
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        except Exception:
            pass
        sys.stdout.write('\033[?25h\033[?1049l')
        sys.stdout.flush()

    def sig_handler(signum, frame):
        cleanup_term()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    def run_busy(msg: str, fn, *args, color=None, progress: bool = True, **kwargs):
        return run_with_spinner(msg, fn, *args, color=color, clear_screen=True, progress=progress, **kwargs)

    try:
        sys.stdout.write('\033[?1049h\033[?25l')
        sys.stdout.flush()
        tty.setcbreak(fd)

        while True:
            term_cols, term_rows = shutil.get_terminal_size((108, 36))
            layout = compute_layout(term_cols)
            lines = []
            selected_line_idx = 0

            crumb = build_breadcrumb(focus, l2_act)
            nav_help = (
                '↑/↓: Select · Enter: Open · Space: Fold · a: Update All · c: Cleanup · u: Updates · r: Rescan · q: Quit'
                if focus is None else
                '↑/↓: Select · Enter: Open · Esc/←: Up One Level · q: Quit'
            )
            lines.append(
                f'  {BOLD}{CYAN}dockver{RESET} {GRAY}v{VERSION}{RESET}  '
                f'{DARK_GRAY}│{RESET}  {crumb}  '
                f'{DARK_GRAY}│{RESET}  {GRAY}{nav_help}{RESET}'
            )

            entries = []
            if focus is None:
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
            if selected_line_idx < scroll_offset + 2:
                scroll_offset = max(0, selected_line_idx - 2)
            elif selected_line_idx >= scroll_offset + avail_rows - 4:
                scroll_offset = max(0, selected_line_idx - avail_rows + 5)
            scroll_offset = max(0, min(scroll_offset, max(0, len(lines) - avail_rows)))

            visible = lines[scroll_offset:scroll_offset + avail_rows]
            buf = ['\033[H']
            for ln in visible:
                buf.append(f'{ln}\033[K\r\n')
            buf.append('\033[J')
            sys.stdout.write(''.join(buf))
            sys.stdout.flush()

            marker_pos = find_ncrush_marker(visible)
            key = read_key_pulsed(timeout=0.5, marker_pos=marker_pos, term_size=(term_cols, term_rows))
            if key is None or key == 'RESIZE':
                continue
            if key == 'CTRL_C':
                break

            # ==================================================================
            # FAILURE DIAGNOSIS REPORT
            # ==================================================================
            if focus is not None and focus[0] == 'failures':
                if key in ('ENTER', 'SPACE', 'ESC', 'BACKSPACE', 'LEFT', 'q', 'Q', 'f', 'F'):
                    focus = None
                    scroll_offset = 0
                elif key in ('UP', 'k'):
                    scroll_offset = max(0, scroll_offset - 2)
                elif key in ('DOWN', 'j'):
                    scroll_offset += 2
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
                        def _sub(pct=None, detail=None, done=None, total=None):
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
                            def _sub(pct=None, detail=None, done=None, total=None):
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
                elif key in ('UP', 'k'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j'):
                    sub_idx = (sub_idx + 1) % len(actions)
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
                elif key in ('UP', 'k'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j'):
                    sub_idx = (sub_idx + 1) % len(actions)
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
                elif key in ('UP', 'k'):
                    sub_idx = (sub_idx - 1) % len(actions)
                elif key in ('DOWN', 'j'):
                    sub_idx = (sub_idx + 1) % len(actions)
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
            elif key in ('UP', 'k') and entries:
                cursor_idx = (cursor_idx - 1) % len(entries)
            elif key in ('DOWN', 'j') and entries:
                cursor_idx = (cursor_idx + 1) % len(entries)
            elif key == 'PGUP' and entries:
                cursor_idx = max(0, cursor_idx - 8)
            elif key == 'PGDN' and entries:
                cursor_idx = min(len(entries) - 1, cursor_idx + 8)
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

    finally:
        cleanup_term()

    render_static(telemetry, updates_only=updates_only)


################################################################################
# CLI Entrypoint
################################################################################

def main():
    parser = argparse.ArgumentParser(
        prog='dockver',
        description='Docker Compose Local vs Upstream Version Checker (ncrush UIUX TUI/CLI)',
    )
    parser.add_argument('path', nargs='?', default=None, help='Docker stacks directory (omit to auto-discover current dir or host-wide)')
    parser.add_argument('-A', '--all', dest='all_host', action='store_true', help='Discover all Docker stacks & containers host-wide regardless of current directory')
    parser.add_argument('-s', '--static', action='store_true', help='Print static table and exit (auto-enabled when piped)')
    parser.add_argument('-u', '--updates-only', action='store_true', help='Only show services with updates/restarts/errors')
    parser.add_argument('--hygiene', action='store_true', help='Inspect Docker storage, stale images, volumes, and build cache only')
    parser.add_argument('--json', action='store_true', help='Output raw JSON')
    parser.add_argument('-w', '--workers', type=int, default=8, help='Parallel registry queries (default: 8)')
    parser.add_argument('-v', '--version', action='version', version=f'dockver v{VERSION}')
    args = parser.parse_args()

    if not args.json:
        apply_ncrush_theme()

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
