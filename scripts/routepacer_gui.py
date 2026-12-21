#!/usr/bin/env python3
"""
routepacer_gui.py - graphical interface (Tkinter) for routepacer.py.

It is only a front end: keep it in the same folder as routepacer.py. It reads
the routes with routepacer.py's own functions (to list them and draw the
elevation profile) and, to build the RoboPacers, runs routepacer.py itself with
the arguments chosen in the window. routepacer.py is not modified.

Worlds, routes, default values and accepted options are read from routepacer.py
and from the installed Zwift every time the window opens, so updates to either
show up here on their own.

Usage: double-click this file (or rename it to .pyw so no console opens), or
    python routepacer_gui.py
"""

import bisect
import contextlib
import io
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
ROUTEPACER = os.path.join(SCRIPT_DIR, 'routepacer.py')
STORAGE_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, '..', 'storage'))
ROBOPACERS_DIR = os.path.join(STORAGE_DIR, 'robopacers')
SETTINGS_FILE = os.path.join(os.path.expanduser('~'), '.routepacer_gui.json')

try:
    sys.path.insert(0, SCRIPT_DIR)
    import routepacer as rp
    IMPORT_ERROR = None
except (Exception, SystemExit) as exc:
    rp, IMPORT_ERROR = None, str(exc) or type(exc).__name__

# routepacer.py functions used to read routes and profiles; without them, the routes come from "--list"
NEEDED = ('WORLD_TO_COURSE', 'find_assets', 'asset_candidates', 'world_number', 'parse_route_xml', 'close_loop',
          'Polyline', 'y_units_per_meter', 'world_settings', 'find_road_xml', 'route_head', 'world_of')
DIRECT = rp is not None and all(hasattr(rp, name) for name in NEEDED)
RP_LOCK = threading.Lock()          # routepacer prints and keeps global caches: one user at a time


def script_options():
    """Options accepted by routepacer.py and their defaults, read from its source (without running it)."""
    try:
        with open(ROUTEPACER, encoding='utf-8') as f:
            source = f.read()
    except OSError:
        return set(), {}
    calls = list(re.finditer(r"add_argument\(\s*['\"](--[\w-]+)['\"]", source))
    flags, defaults = set(), {}
    for i, match in enumerate(calls):
        flag = match.group(1)
        flags.add(flag)
        end = calls[i + 1].start() if i + 1 < len(calls) else match.end() + 800
        found = re.search(r'default\s*=\s*([^,\n)]+)', source[match.end():end])
        if found:
            raw = found.group(1).strip()
            try:
                defaults[flag] = '%g' % float(raw)
            except ValueError:
                value = getattr(rp, raw, None) if rp else None
                if isinstance(value, (int, float)):
                    defaults[flag] = '%g' % value
    return flags, defaults


SCRIPT_FLAGS, SCRIPT_DEFAULTS = script_options()
WORLDS = [name for _, name in rp.WORLD_TO_COURSE.values()] if rp and hasattr(rp, 'WORLD_TO_COURSE') else [
    'Watopia', 'Richmond', 'London', 'New York', 'Innsbruck', 'Bologna', 'Yorkshire', 'Crit City',
    'Makuri Islands', 'France', 'Paris', 'Gravel Mountain', 'Scotland']
ALL_WORLDS = 'All worlds'
WKG_CHIPS = ['1.5', '2.0', '2.5', '3.0', '3.5', '4.0', '4.5', '5.0']
CRR_PRESETS = ['', '0.004  pavement', '0.0055  brick', '0.0065  cobbles / wood',
               '0.012  gravel', '0.016  dirt', '0.025  grass']

# fields of the "advanced" window: (name, label, hint, tab). Empty = routepacer.py's default.
ADVANCED = [
    ('climb_ratio', 'Climb factor', '× flat-road power', 'Power'),
    ('descent_ratio', 'Descent factor', '× flat-road power', 'Power'),
    ('slope_threshold', 'Slope threshold (%)', 'the factors apply from this grade on', 'Power'),
    ('slope_raw', 'Raw slope', 'like the pacers recorded with standalone_power.py', 'Power'),
    ('crr', 'Rolling resistance (Crr)', 'empty = from the surface of each road', 'Physics'),
    ('cda', 'CdA (m²)', 'empty = from the bike', 'Physics'),
    ('traffic', 'Traffic side', 'Auto = the world\'s', 'Lane'),
    ('lane_position', 'Lane position', '0 inner limit, 0.5 centred, 1 outer edge', 'Lane'),
    ('lane', 'Fixed distance from centre (m)', 'ignores the road limits', 'Lane'),
    ('wander', 'Lateral wander (m)', '0 = none', 'Lane'),
    ('height', 'Height (cm)', 'empty = the profile\'s', 'Rider'),
    ('first_name', 'First name', 'empty = the profile\'s', 'Rider'),
    ('last_name', 'Last name', 'empty = the profile\'s', 'Rider'),
    ('id', 'Player id', 'only with a single W/kg', 'Rider'),
    ('folder', 'Folder name', 'only with a single W/kg', 'Rider'),
    ('course', 'Course id', 'empty = the world\'s', 'Other'),
    ('start_distance', 'Start distance (m)', 'empty = the lead-in', 'Other'),
    ('extra', 'Extra arguments', 'passed as they are, for new options of the script', 'Other'),
    ('assets', 'Zwift assets', 'empty = the usual install locations', 'Folders'),
    ('routes_dir', 'Extracted XMLs', 'folder with worldN/routes/routes*.xml (instead of the assets)', 'Folders'),
    ('template', 'Template profile', 'a profile.bin, or a folder with one per category', 'Folders'),
    ('out', 'Output folder', 'empty = ../storage/robopacers', 'Folders'),
    ('storage', 'Storage', 'for peloton.txt (empty = ../storage)', 'Folders'),
    ('compare', 'Compare with route.bin', 'recorded by Zwift', 'Folders'),
]
DIR_FIELDS = {'assets', 'routes_dir', 'out', 'storage'}
FILE_FIELDS = {'template', 'compare'}
FLOATS = {'weight': 'Weight', 'watts': 'Flat-road power', 'height': 'Height', 'climb_ratio': 'Climb factor',
          'descent_ratio': 'Descent factor', 'cda': 'CdA', 'lane_position': 'Lane position',
          'lane': 'Fixed distance', 'wander': 'Lateral wander', 'start_distance': 'Start distance'}
POSITIVE = {'weight', 'watts', 'height', 'climb_ratio', 'descent_ratio', 'cda'}
INTS = {'slope_threshold': 'Slope threshold', 'course': 'Course id', 'id': 'Player id', 'peloton': 'Peloton bots'}
BAD_FOLDER_CHARS = '\\/:*?"<>|'

BG, PANEL, TEXT, MUTED, LINE = '#f4f5f7', '#ffffff', '#1d2330', '#6b7385', '#dde1e8'
ACCENT, ACCENT_DARK, ACCENT_SOFT, HEADER, WARN = '#fc6719', '#e0550c', '#ffe7d9', '#1d2330', '#b4570a'
GRADE_COLORS = [(-99, '#8cb4dc'), (1, '#a5cf6e'), (3, '#f2c94c'), (6, '#f2994a'), (9, '#eb5757')]
FONT = ('Segoe UI', 10)


def flag_of(name):
    return '--' + name.replace('_', '-')


def default_of(name):
    return SCRIPT_DEFAULTS.get(flag_of(name), '')


def to_number(text):
    """'2,5' and '2.5' -> 2.5; None if it is not a number."""
    try:
        return float(str(text).strip().replace(',', '.'))
    except ValueError:
        return None


def norm(text):
    """A number written with a decimal comma -> with a dot (routepacer.py expects a dot)."""
    text = str(text).strip()
    return text.replace(',', '.') if re.fullmatch(r'-?\d+,\d+', text) else text


def split_wkg(text):
    """'2,5 3.5; 4' -> ['2.5', '3.5', '4']: a comma between digits is decimal, spaces or ; separate values."""
    values = []
    for token in re.split(r'[\s;]+', text.strip()):
        if not token:
            continue
        values.extend([norm(token)] if re.fullmatch(r'\d+,\d+', token) else [t for t in token.split(',') if t])
    return values


def same_number(a, b):
    x, y = to_number(a), to_number(b)
    return x is not None and y is not None and abs(x - y) < 1e-9


def category(wkg):
    if rp and hasattr(rp, 'category_letter'):
        return rp.category_letter(wkg)
    return 'A' if wkg > 4 else 'B' if wkg >= 3.3 else 'C' if wkg >= 2.5 else 'D'


PROFILE_WEIGHT = {}


def profile_weight(letter):
    """Weight (kg) of the built-in profile of a category: what routepacer.py uses when no weight is given."""
    if letter not in PROFILE_WEIGHT:
        try:
            PROFILE_WEIGHT[letter] = rp.builtin_profile(letter).weight_in_grams / 1000 or 65.0
        except Exception:
            PROFILE_WEIGHT[letter] = 65.0
    return PROFILE_WEIGHT[letter]


def grade_color(grade):
    color = GRADE_COLORS[0][1]
    for limit, c in GRADE_COLORS:
        if grade >= limit:
            color = c
    return color


def command_text(args):
    """Command line to copy, quoted for the system (cmd/PowerShell on Windows, sh elsewhere)."""
    if os.name == 'nt':
        return 'python routepacer.py ' + subprocess.list2cmdline(args)
    return 'python routepacer.py ' + ' '.join(shlex.quote(a) for a in args)


def split_extra(text):
    """Extra arguments typed as in a terminal (keeps the backslashes of Windows paths)."""
    parts = shlex.split(text, posix=False)
    return [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in '"\'' else p for p in parts]


def python_for_child():
    """routepacer.py needs a python with a console to return its output: use python instead of pythonw."""
    exe = sys.executable
    if os.path.basename(exe).lower() == 'pythonw.exe':
        candidate = os.path.join(os.path.dirname(exe), 'python.exe')
        if os.path.isfile(candidate):
            return candidate
    return exe


def parse_listing(lines):
    """Output of 'routepacer.py --list' -> routes (only used when the script's functions are not available)."""
    routes = []
    for line in lines:
        if not line.startswith('world') or ' m  ' not in line:
            continue
        head, name = line.split(' m  ', 1)
        parts = head.split()
        meters = to_number(parts[-1]) if parts else None
        if meters is None or len(parts) < 3:
            continue
        routes.append({'name': name.strip(), 'hash': parts[-2], 'world_no': parts[0][5:],
                       'world': ' '.join(parts[1:-2]), 'km': meters / 1000})
    return routes


class QueueWriter(io.TextIOBase):
    """print() of routepacer (used as a module) -> output tab."""

    def __init__(self, q):
        self.q = q

    def write(self, text):
        for line in text.splitlines():
            if line.strip():
                self.q.put(('log', line))
        return len(text)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('RoutePacer')
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        width, height = min(1280, sw - 40), min(860, sh - 90)
        self.geometry('%dx%d+%d+%d' % (width, height, max(0, (sw - width) // 2), max(0, (sh - height) // 2 - 20)))
        self.minsize(min(980, width), min(620, height))
        self.configure(bg=BG)
        self.q = queue.Queue()
        self.proc = None
        self.dry = False
        self.stopped = False
        self.closing = False
        self.routes = []
        self.route_info = None      # chosen route (dict of the list) or {'path': ...} for a route XML
        self.profile = None
        self.pending_cat = None
        self.list_request = 0
        self.run_rows = []
        self.v = {}

        self._styles()
        self._make_vars()
        self._load_settings()
        self._build()
        self.protocol('WM_DELETE_WINDOW', self._close)
        self.after(80, self._pump)
        self._update_all()
        self._refresh_pacers()
        self._startup_checks()

    # ================================================================ style
    def _styles(self):
        s = ttk.Style(self)
        s.theme_use('clam')
        s.configure('.', background=PANEL, foreground=TEXT, font=FONT, bordercolor=LINE,
                    lightcolor=PANEL, darkcolor=PANEL, troughcolor=BG, focuscolor=ACCENT, selectbackground=ACCENT)
        s.configure('App.TFrame', background=BG)
        s.configure('Panel.TFrame', background=PANEL)
        s.configure('Header.TFrame', background=HEADER)
        s.configure('Header.TLabel', background=HEADER, foreground='white', font=('Segoe UI Semibold', 15))
        s.configure('HeaderSub.TLabel', background=HEADER, foreground='#aab2c3')
        s.configure('Title.TLabel', font=('Segoe UI Semibold', 12))
        s.configure('Section.TLabel', font=('Segoe UI Semibold', 10), foreground=TEXT)
        s.configure('Muted.TLabel', foreground=MUTED)
        s.configure('Small.TLabel', foreground=MUTED, font=('Segoe UI', 9))
        s.configure('Stat.TLabel', font=('Segoe UI Semibold', 13))
        s.configure('Big.TLabel', font=('Segoe UI Semibold', 14))
        s.configure('TEntry', fieldbackground=PANEL, padding=5, insertcolor=TEXT)
        s.configure('TCombobox', fieldbackground=PANEL, padding=4, arrowsize=14)
        s.map('TCombobox', fieldbackground=[('readonly', PANEL)], selectbackground=[('readonly', PANEL)],
              selectforeground=[('readonly', TEXT)])
        s.configure('TSpinbox', fieldbackground=PANEL, padding=4, arrowsize=12)
        s.configure('TButton', padding=(12, 6), background='#eef0f3', bordercolor=LINE)
        s.map('TButton', background=[('disabled', '#f3f4f6'), ('active', '#e3e6eb')],
              foreground=[('disabled', '#a8aebb')])
        s.configure('Accent.TButton', background=ACCENT, foreground='white', bordercolor=ACCENT,
                    font=('Segoe UI Semibold', 11), padding=(20, 8))
        s.map('Accent.TButton', background=[('disabled', '#f6c3a6'), ('active', ACCENT_DARK)],
              foreground=[('disabled', 'white')])
        s.configure('Link.TButton', background=PANEL, foreground=ACCENT_DARK, bordercolor=PANEL, padding=(4, 2))
        s.map('Link.TButton', background=[('active', ACCENT_SOFT)], foreground=[('disabled', '#c9ccd3')])
        s.configure('Chip.Toolbutton', background='#eef0f3', padding=(11, 5), bordercolor=LINE, anchor='center')
        s.map('Chip.Toolbutton', background=[('selected', ACCENT), ('active', '#e3e6eb')],
              foreground=[('selected', 'white')], bordercolor=[('selected', ACCENT)])
        s.configure('TCheckbutton', background=PANEL, indicatorbackground=PANEL)
        s.map('TCheckbutton', indicatorbackground=[('selected', ACCENT)], indicatorforeground=[('selected', 'white')])
        s.configure('Treeview', background=PANEL, fieldbackground=PANEL, rowheight=26, bordercolor=LINE)
        s.map('Treeview', background=[('selected', ACCENT_SOFT)], foreground=[('selected', TEXT)])
        s.configure('Treeview.Heading', background='#eef0f3', foreground=MUTED, font=('Segoe UI Semibold', 9),
                    padding=(6, 5), bordercolor=LINE)
        s.map('Treeview.Heading', background=[('active', '#e3e6eb')])
        s.configure('TNotebook', background=BG, bordercolor=LINE, tabmargins=(0, 0, 0, 0))
        s.configure('TNotebook.Tab', padding=(14, 6), background='#e7e9ee', foreground=MUTED)
        s.map('TNotebook.Tab', background=[('selected', PANEL)], foreground=[('selected', TEXT)])
        s.configure('Horizontal.TProgressbar', background=ACCENT, troughcolor='#eef0f3', bordercolor=LINE,
                    lightcolor=ACCENT, darkcolor=ACCENT)
        s.configure('TPanedwindow', background=BG)
        s.configure('Sash', sashthickness=8, background=BG)

    # ================================================================ variables and saved settings
    def _make_vars(self):
        for name, value in (('world', 'Watopia'), ('route', ''), ('search', ''), ('wkg', '2.5'), ('weight', ''),
                            ('watts', ''), ('letter', 'Auto'), ('bike', 'road'), ('peloton', '20'),
                            ('traffic', 'Auto'), ('crr', '')):
            self.v[name] = tk.StringVar(value=value)
        for name in ('peloton_on', 'slope_raw'):
            self.v[name] = tk.BooleanVar(value=False)
        for name, *_ in ADVANCED:
            self.v.setdefault(name, tk.StringVar(value=''))
        self.chip_vars = {w: tk.BooleanVar() for w in WKG_CHIPS}

    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding='utf-8') as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                return
        except (OSError, ValueError):
            return
        for name, value in saved.items():
            var = self.v.get(name)
            if var is None or name in ('route', 'search'):
                continue
            if isinstance(var, tk.BooleanVar):
                if isinstance(value, bool):
                    var.set(value)
            elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
                var.set(str(value))
        if self.v['world'].get() not in WORLDS + [ALL_WORLDS]:
            self.v['world'].set(WORLDS[0])
        if self.v['letter'].get() not in ('Auto', 'A', 'B', 'C', 'D'):
            self.v['letter'].set('Auto')
        if self.v['bike'].get() not in ('road', 'tt'):
            self.v['bike'].set('road')
        if self.v['traffic'].get() not in ('Auto', 'right', 'left'):
            self.v['traffic'].set('Auto')
        for name, *_ in ADVANCED:            # same as the default: keep it empty, so a new default of the script applies
            if default_of(name) and same_number(self.v[name].get(), default_of(name)):
                self.v[name].set('')

    def _save_settings(self):
        data = {name: var.get() for name, var in self.v.items() if name not in ('route', 'search')}
        try:
            with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=1, ensure_ascii=False)
        except OSError:
            pass

    def _close(self):
        if self.proc and not messagebox.askyesno('RoutePacer', 'A RoboPacer is still being built. Stop it and quit?'):
            return
        self.closing = True
        self._save_settings()
        if self.proc:
            self.proc.terminate()
        self.destroy()

    def destroy(self):
        for job in self.tk.splitlist(self.tk.call('after', 'info')):   # no "invalid command name" noise on exit
            self.after_cancel(job)
        super().destroy()

    # ================================================================ layout
    def _build(self):
        header = ttk.Frame(self, style='Header.TFrame', padding=(20, 12))
        header.pack(fill='x')
        ttk.Label(header, text='RoutePacer', style='Header.TLabel').pack(side='left')
        ttk.Label(header, text='   RoboPacers for zoffline from any Zwift route', style='HeaderSub.TLabel').pack(
            side='left', pady=(4, 0))

        vertical = ttk.PanedWindow(self, orient='vertical')
        vertical.pack(fill='both', expand=True, padx=12, pady=12)
        top = ttk.PanedWindow(vertical, orient='horizontal')
        vertical.add(top, weight=3)
        left = ttk.Frame(top, style='Panel.TFrame', padding=16)
        right = ttk.Frame(top, style='Panel.TFrame', padding=16)
        top.add(left, weight=3)
        top.add(right, weight=2)
        self._build_route_panel(left)
        self._build_pacer_panel(right)

        bottom = ttk.Frame(vertical, style='App.TFrame')
        vertical.add(bottom, weight=2)
        self._build_action_bar(bottom)
        self._build_bottom_tabs(bottom)

        for name, var in self.v.items():
            if name != 'search':
                var.trace_add('write', lambda *_: self._update_all())
        for name in ('out', 'storage'):
            self.v[name].trace_add('write', lambda *_: self._schedule_pacer_refresh())

    def _build_route_panel(self, parent):
        head = ttk.Frame(parent, style='Panel.TFrame')
        head.pack(fill='x')
        ttk.Label(head, text='1  Route', style='Title.TLabel').pack(side='left')
        ttk.Button(head, text='Use a route XML...', style='Link.TButton', command=self._pick_route_xml).pack(side='right')

        bar = ttk.Frame(parent, style='Panel.TFrame')
        bar.pack(fill='x', pady=(10, 8))
        world = ttk.Combobox(bar, textvariable=self.v['world'], values=[ALL_WORLDS] + WORLDS, state='readonly', width=18)
        world.pack(side='left')
        world.bind('<<ComboboxSelected>>', lambda _: self._load_routes())
        self.btn_reload = ttk.Button(bar, text='↻', width=3, command=self._load_routes)
        self.btn_reload.pack(side='left', padx=(4, 0))
        ttk.Label(bar, text='Search', style='Muted.TLabel').pack(side='left', padx=(14, 6))
        ttk.Entry(bar, textvariable=self.v['search']).pack(side='left', fill='x', expand=True)
        self.v['search'].trace_add('write', lambda *_: self._fill_routes())
        self.route_count = ttk.Label(bar, text='', style='Small.TLabel')
        self.route_count.pack(side='left', padx=(10, 0))

        tree_box = ttk.Frame(parent, style='Panel.TFrame')
        tree_box.pack(fill='both', expand=True)
        cols = ('name', 'world', 'km', 'hash')
        self.tree = ttk.Treeview(tree_box, columns=cols, show='headings', selectmode='browse', height=6)
        for col, text, width, anchor in (('name', 'Route', 300, 'w'), ('world', 'World', 130, 'w'),
                                         ('km', 'km', 70, 'e'), ('hash', 'nameHash', 110, 'e')):
            self.tree.heading(col, text=text, anchor=anchor, command=lambda c=col: self._sort_by(c))
            self.tree.column(col, width=width, anchor=anchor, stretch=(col == 'name'))
        self.tree.tag_configure('odd', background='#fafbfc')
        sb = ttk.Scrollbar(tree_box, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        sb.pack(side='left', fill='y')
        self.tree.bind('<<TreeviewSelect>>', self._on_select)
        self.sort_key, self.sort_rev = 'name', False

        info = ttk.Frame(parent, style='Panel.TFrame')
        info.pack(fill='x', pady=(12, 4))
        self.route_title = ttk.Label(info, text='Pick a route', style='Big.TLabel')
        self.route_title.pack(side='left')
        self.route_badge = ttk.Label(info, text='', style='Small.TLabel')
        self.route_badge.pack(side='left', padx=10, pady=(4, 0))

        stats = ttk.Frame(parent, style='Panel.TFrame')
        stats.pack(fill='x')
        self.stat = {}
        for key, label in (('dist', 'Distance'), ('asc', 'Ascent'), ('max', 'Steepest'), ('lap', 'Type')):
            box = ttk.Frame(stats, style='Panel.TFrame')
            box.pack(side='left', padx=(0, 28))
            ttk.Label(box, text=label, style='Small.TLabel').pack(anchor='w')
            self.stat[key] = ttk.Label(box, text='-', style='Stat.TLabel')
            self.stat[key].pack(anchor='w')

        self.canvas = tk.Canvas(parent, height=190, bg=PANEL, highlightthickness=0)
        self.canvas.pack(fill='x', pady=(8, 0))
        self.canvas.bind('<Configure>', lambda _: self._draw_profile())
        self.canvas.bind('<Motion>', self._hover_profile)
        self.canvas.bind('<Leave>', lambda _: self.canvas.delete('hover'))

    def _section(self, parent, text, pady=(16, 6)):
        ttk.Label(parent, text=text, style='Section.TLabel').pack(anchor='w', pady=pady)

    def _build_pacer_panel(self, parent):
        ttk.Label(parent, text='2  Pacer', style='Title.TLabel').pack(anchor='w')

        self._section(parent, 'Power (W/kg) - one pacer per value', pady=(12, 6))
        chips = ttk.Frame(parent, style='Panel.TFrame')
        chips.pack(fill='x')
        for i, w in enumerate(WKG_CHIPS):
            ttk.Checkbutton(chips, text=w, style='Chip.Toolbutton', variable=self.chip_vars[w], width=4,
                            command=self._chips_to_wkg).grid(row=0, column=i, padx=(0, 4), sticky='ew')
        other = ttk.Frame(parent, style='Panel.TFrame')
        other.pack(fill='x', pady=(8, 0))
        ttk.Label(other, text='Values:', style='Muted.TLabel').pack(side='left')
        ttk.Entry(other, textvariable=self.v['wkg'], width=22).pack(side='left', padx=6)
        ttk.Label(other, text='e.g. 2.2 3.1 (separated by spaces)', style='Small.TLabel').pack(side='left')
        self.wkg_preview = ttk.Label(parent, text='', style='Small.TLabel', justify='left', wraplength=460)
        self.wkg_preview.pack(anchor='w', pady=(6, 0))

        grid = ttk.Frame(parent, style='Panel.TFrame')
        grid.pack(fill='x', pady=(12, 0))
        for col, (label, name, hint) in enumerate((('Weight (kg)', 'weight', 'empty = the profile\'s'),
                                                    ('Flat-road power (W)', 'watts', 'empty = W/kg × weight'))):
            box = ttk.Frame(grid, style='Panel.TFrame')
            box.grid(row=0, column=col, sticky='ew', padx=(0, 12))
            ttk.Label(box, text=label, style='Section.TLabel').pack(anchor='w')
            ttk.Entry(box, textvariable=self.v[name], width=14).pack(anchor='w', fill='x', pady=3)
            ttk.Label(box, text=hint, style='Small.TLabel').pack(anchor='w')
        box = ttk.Frame(grid, style='Panel.TFrame')
        box.grid(row=0, column=2, sticky='ew')
        ttk.Label(box, text='Category', style='Section.TLabel').pack(anchor='w')
        ttk.Combobox(box, textvariable=self.v['letter'], values=['Auto', 'A', 'B', 'C', 'D'], state='readonly',
                     width=8).pack(anchor='w', pady=3)
        ttk.Label(box, text='Auto = from the power', style='Small.TLabel').pack(anchor='w')
        grid.columnconfigure((0, 1), weight=1)

        self._section(parent, 'Bike')
        bike = ttk.Frame(parent, style='Panel.TFrame')
        bike.pack(anchor='w')
        ttk.Radiobutton(bike, text='Road', value='road', variable=self.v['bike'], style='Chip.Toolbutton').pack(side='left')
        ttk.Radiobutton(bike, text='Time trial (TT)', value='tt', variable=self.v['bike'],
                        style='Chip.Toolbutton').pack(side='left', padx=4)
        ttk.Label(parent, text='TT: 17% lower CdA and 4 kg heavier', style='Small.TLabel').pack(anchor='w', pady=(4, 0))

        self._section(parent, 'Peloton')
        pel = ttk.Frame(parent, style='Panel.TFrame')
        pel.pack(anchor='w')
        ttk.Checkbutton(pel, text='Add a peloton with', variable=self.v['peloton_on']).pack(side='left')
        ttk.Spinbox(pel, from_=1, to=500, width=5, textvariable=self.v['peloton']).pack(side='left', padx=6)
        ttk.Label(pel, text='bots (peloton.txt)').pack(side='left')

        adv = ttk.Frame(parent, style='Panel.TFrame')
        adv.pack(fill='x', side='bottom')
        ttk.Separator(adv).pack(fill='x', pady=(0, 10))
        ttk.Button(adv, text='Advanced options...', command=self._open_advanced).pack(side='left')
        self.adv_label = ttk.Label(adv, text='', style='Small.TLabel')
        self.adv_label.pack(side='left', padx=10)

    def _build_action_bar(self, parent):
        bar = ttk.Frame(parent, style='Panel.TFrame', padding=(16, 12))
        bar.pack(fill='x', pady=(0, 8))
        self.btn_run = ttk.Button(bar, text='Build RoboPacer', style='Accent.TButton', command=lambda: self._run(False))
        self.btn_run.pack(side='left')
        self.btn_dry = ttk.Button(bar, text='Dry run', command=lambda: self._run(True))
        self.btn_dry.pack(side='left', padx=8)
        self.btn_stop = ttk.Button(bar, text='Stop', command=self._stop, state='disabled')
        self.btn_stop.pack(side='left')
        self.status = ttk.Label(bar, text='Ready', style='Muted.TLabel')
        self.status.pack(side='left', padx=(16, 0))
        self.progress = ttk.Progressbar(bar, mode='indeterminate', length=140)
        ttk.Button(bar, text='Copy command', style='Link.TButton', command=self._copy_command).pack(side='right')

    def _build_bottom_tabs(self, parent):
        nb = ttk.Notebook(parent)
        nb.pack(fill='both', expand=True)
        self.tabs = nb

        res = ttk.Frame(nb, style='Panel.TFrame', padding=8)
        nb.add(res, text='Result')
        cols = ('folder', 'cat', 'power', 'lap', 'speed', 'state')
        self.results = ttk.Treeview(res, columns=cols, show='headings', height=4)
        for col, text, width, anchor in (('folder', 'Pacer', 330, 'w'), ('cat', 'Cat.', 50, 'center'),
                                         ('power', 'Power descent/flat/climb', 200, 'center'),
                                         ('lap', 'Lap', 80, 'e'), ('speed', 'Average', 90, 'e'),
                                         ('state', 'Status', 200, 'w')):
            self.results.heading(col, text=text, anchor=anchor)
            self.results.column(col, width=width, anchor=anchor, stretch=(col in ('folder', 'state')))
        self.results.tag_configure('ok', foreground='#1f8a4c')
        self.results.tag_configure('dry', foreground=MUTED)
        self.results.tag_configure('bad', foreground='#c0392b')
        self.results.pack(fill='both', expand=True)

        out = ttk.Frame(nb, style='Panel.TFrame')
        nb.add(out, text='Script output')
        self.log = tk.Text(out, wrap='word', font=('Consolas', 9), bg='#15181e', fg='#d5d9e0', relief='flat',
                           padx=10, pady=8, insertbackground='#d5d9e0', height=6)
        sb = ttk.Scrollbar(out, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side='left', fill='both', expand=True)
        sb.pack(side='left', fill='y')
        for tag, color in (('cmd', '#6cb6ff'), ('err', '#ff7b6b'), ('ok', '#5cc98a'), ('warn', '#e0b84f')):
            self.log.tag_configure(tag, foreground=color)

        ex = ttk.Frame(nb, style='Panel.TFrame', padding=8)
        nb.add(ex, text='Existing RoboPacers')
        bar = ttk.Frame(ex, style='Panel.TFrame')
        bar.pack(fill='x', pady=(0, 6))
        ttk.Button(bar, text='Refresh', command=self._refresh_pacers).pack(side='left')
        ttk.Button(bar, text='Open folder', command=self._open_pacer_folder).pack(side='left', padx=6)
        ttk.Label(bar, text='Restart the zoffline server to load new pacers.', style='Small.TLabel').pack(side='right')
        cols = ('folder', 'bots', 'files')
        self.pacers = ttk.Treeview(ex, columns=cols, show='headings', height=4)
        for col, text, width in (('folder', 'Folder', 420), ('bots', 'Peloton bots', 120), ('files', 'Files', 200)):
            self.pacers.heading(col, text=text, anchor='w')
            self.pacers.column(col, width=width)
        self.pacers.pack(fill='both', expand=True)
        self.pacers.bind('<Double-1>', lambda _: self._open_pacer_folder())

    def _startup_checks(self):
        if not os.path.isfile(ROUTEPACER):
            self._log('routepacer.py not found in %s. Keep this interface in the same folder.' % SCRIPT_DIR, 'err')
            self._set_status('routepacer.py not found', WARN)
            self.tabs.select(1)
            return
        if IMPORT_ERROR:
            self._log('Warning: routepacer.py could not be loaded as a module (%s).' % IMPORT_ERROR, 'warn')
        elif not DIRECT:
            self._log('Warning: this version of routepacer.py changed its internal functions; the routes are read '
                      'with "--list" and the elevation profile is not available.', 'warn')
        used = {flag_of(n) for n, *_ in ADVANCED if n != 'extra'} | {
            '--route', '--world', '--wkg', '--weight', '--watts', '--letter', '--bike', '--peloton', '--dry-run', '--list'}
        if SCRIPT_FLAGS:
            missing = sorted(used - SCRIPT_FLAGS)
            new = sorted(SCRIPT_FLAGS - used)
            if missing:
                self._log('Warning: routepacer.py no longer accepts %s; these options are ignored.' % ', '.join(missing), 'warn')
            if new:
                self._log('Note: routepacer.py has options this interface does not show: %s. Use "Extra arguments" '
                          '(Advanced options > Other) to pass them.' % ', '.join(new), 'warn')
        self.after(150, self._load_routes)

    # ================================================================ advanced options
    def _open_advanced(self):
        if getattr(self, 'adv_win', None) and self.adv_win.winfo_exists():
            self.adv_win.lift()
            return
        win = self.adv_win = tk.Toplevel(self)
        win.title('Advanced options')
        win.configure(bg=PANEL)
        win.transient(self)
        win.geometry('680x540')
        win.minsize(560, 460)
        self.adv_source = self._route_source()
        bar = ttk.Frame(win, style='Panel.TFrame', padding=(12, 0, 12, 12))
        bar.pack(fill='x', side='bottom')
        ttk.Button(bar, text='Restore defaults', command=self._reset_advanced).pack(side='left')
        ttk.Button(bar, text='Close', style='Accent.TButton', command=self._close_advanced).pack(side='right')
        win.protocol('WM_DELETE_WINDOW', self._close_advanced)
        nb = ttk.Notebook(win)
        nb.pack(fill='both', expand=True, padx=12, pady=12)
        pages = {}
        for name, label, hint, page in ADVANCED:
            if page not in pages:
                frame = ttk.Frame(nb, style='Panel.TFrame', padding=16)
                frame.columnconfigure(1, weight=1)
                nb.add(frame, text=page)
                pages[page] = frame
            frame = pages[page]
            row = frame.grid_size()[1]
            supported = not SCRIPT_FLAGS or name == 'extra' or flag_of(name) in SCRIPT_FLAGS
            if default_of(name):
                hint = '%s  (empty = the script\'s default: %s)' % (hint, default_of(name))
            if not supported:
                hint = 'not accepted by this version of routepacer.py'
            if name == 'slope_raw':
                ttk.Checkbutton(frame, text=label, variable=self.v['slope_raw'],
                                state='normal' if supported else 'disabled').grid(row=row, column=0, columnspan=2,
                                                                                  sticky='w', pady=(6, 0))
                ttk.Label(frame, text=hint, style='Small.TLabel').grid(row=row + 1, column=0, columnspan=2, sticky='w', pady=(0, 6))
                continue
            ttk.Label(frame, text=label, style='Section.TLabel').grid(row=row, column=0, sticky='w', padx=(0, 12), pady=(6, 0))
            if name == 'crr':
                widget = ttk.Combobox(frame, textvariable=self.v[name], values=CRR_PRESETS)
            elif name == 'traffic':
                widget = ttk.Combobox(frame, textvariable=self.v[name], values=['Auto', 'right', 'left'], state='readonly')
            elif name in DIR_FIELDS or name in FILE_FIELDS:
                widget = ttk.Frame(frame, style='Panel.TFrame')
                ttk.Entry(widget, textvariable=self.v[name]).pack(side='left', fill='x', expand=True)
                ttk.Button(widget, text='...', width=3, command=lambda n=name: self._browse(n)).pack(side='left', padx=(4, 0))
            else:
                widget = ttk.Entry(frame, textvariable=self.v[name])
            if not supported:
                for child in [widget] + list(widget.winfo_children()):
                    child.configure(state='disabled')
            widget.grid(row=row, column=1, sticky='ew', pady=(6, 0))
            ttk.Label(frame, text=hint, style='Small.TLabel', wraplength=420).grid(row=row + 1, column=1, sticky='w')

    def _close_advanced(self):
        self.adv_win.destroy()
        if self._route_source() != self.adv_source:     # the assets or the XML folder changed: list again
            self._load_routes()

    def _browse(self, name):
        start = self.v[name].get().strip()
        start_dir = start if os.path.isdir(start) else os.path.dirname(start) if start else SCRIPT_DIR
        if name in DIR_FIELDS:
            chosen = filedialog.askdirectory(initialdir=start_dir, parent=self.adv_win)
        else:
            chosen = filedialog.askopenfilename(initialdir=start_dir, parent=self.adv_win)
        if chosen:
            self.v[name].set(os.path.normpath(chosen))

    def _reset_advanced(self):
        for name, *_ in ADVANCED:
            self.v[name].set(False if name == 'slope_raw' else 'Auto' if name == 'traffic' else '')

    def _changed_advanced(self):
        count = 0
        for name, *_ in ADVANCED:
            value = self.v[name].get()
            if name == 'slope_raw':
                count += bool(value)
            elif name == 'traffic':
                count += value != 'Auto'
            elif str(value).strip() and not same_number(value, default_of(name)):
                count += 1
        return count

    # ================================================================ routes
    def _route_source(self):
        return (self.v['routes_dir'].get().strip(), self.v['assets'].get().strip())

    def _load_routes(self):
        self.list_request += 1
        request = self.list_request
        world = self.v['world'].get()
        routes_dir, assets_arg = self._route_source()
        self.routes = []
        self._fill_routes()
        self.route_count.config(text='reading routes...')
        self.btn_reload.configure(state='disabled')

        def work():
            try:
                if routes_dir:
                    routes = self._list_routes_dir(routes_dir, world)
                elif DIRECT:
                    routes = self._list_assets(assets_arg or None, world)
                else:
                    routes = self._list_by_script(assets_arg, world)
                self.q.put(('routes', (request, routes, None)))
            except SystemExit as exc:
                self.q.put(('routes', (request, [], str(exc))))
            except Exception as exc:
                self.q.put(('routes', (request, [], '%s: %s' % (type(exc).__name__, exc))))
        threading.Thread(target=work, daemon=True).start()

    def _list_assets(self, assets_arg, world):
        with RP_LOCK, contextlib.redirect_stdout(QueueWriter(self.q)):
            worlds = list(rp.WORLD_TO_COURSE) if world == ALL_WORLDS else [rp.world_number(world)]
            assets = rp.find_assets(assets_arg)
            found = rp.asset_candidates(assets, worlds)
        return [{'name': name, 'hash': name_hash, 'world_no': world_no, 'world': rp.WORLD_TO_COURSE[world_no][1],
                 'km': (to_number(dist) or 0) / 1000, 'data': data}
                for _, name, name_hash, (world_no, data, dist) in found]

    def _list_routes_dir(self, routes_dir, world):
        if not os.path.isdir(routes_dir):
            raise SystemExit('the folder of extracted XMLs does not exist: %s' % routes_dir)
        wanted = None if world == ALL_WORLDS else (rp.world_number(world) if DIRECT else None)
        routes = []
        for root, _, files in os.walk(routes_dir):
            for name in files:
                if not re.match(r'routes\d+\.xml$', name):
                    continue
                path = os.path.join(root, name)
                world_no = rp.world_of(path) if DIRECT else (re.search(r'world(\d+)', path) or [None, None])[1]
                if wanted and world_no != wanted:
                    continue
                with open(path, encoding='utf-8-sig', errors='replace') as f:
                    head = f.read(4096)
                tag = re.search(r'<route\b[^>]*>', head)
                if not tag:
                    continue
                attr = lambda key: (re.search(r'\b%s="([^"]*)"' % key, tag.group(0)) or [None, ''])[1]
                world_name = rp.WORLD_TO_COURSE[world_no][1] if DIRECT and world_no in rp.WORLD_TO_COURSE else (
                    'world%s' % world_no if world_no else '?')
                routes.append({'name': attr('name').strip() or name, 'hash': attr('nameHash'), 'world_no': world_no,
                               'world': world_name, 'km': (to_number(attr('distanceInMeters')) or 0) / 1000, 'path': path})
        if not routes:
            raise SystemExit('no routes*.xml found in %s%s' % (routes_dir, '' if not wanted else ' for %s' % world))
        return routes

    def _list_by_script(self, assets_arg, world):
        args = ['--list'] + ([] if world == ALL_WORLDS else ['--world', world]) + (['--assets', assets_arg] if assets_arg else [])
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        done = subprocess.run([python_for_child(), '-u', ROUTEPACER] + args, cwd=SCRIPT_DIR, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', creationflags=flags,
                              env=dict(os.environ, PYTHONIOENCODING='utf-8'))
        lines = (done.stdout + done.stderr).splitlines()
        for line in lines:
            if not line.startswith('world'):
                self.q.put(('log', line))
        routes = parse_listing(lines)
        if done.returncode != 0 and not routes:
            raise SystemExit('routepacer.py --list failed (exit code %d)' % done.returncode)
        return routes

    def _fill_routes(self):
        self.tree.delete(*self.tree.get_children())
        text = self.v['search'].get().strip().lower()
        rows = [r for r in self.routes if not text or text in r['name'].lower() or text in r['hash']]
        key = self.sort_key
        rows.sort(key=lambda r: r[key] if key == 'km' else str(r[key]).lower(), reverse=self.sort_rev)
        current = self.route_info if self.route_info and 'hash' in self.route_info else None
        seen = set()
        for i, r in enumerate(rows):
            iid = '%s|%s|%s' % (r['world_no'], r['hash'], r.get('path', ''))
            if iid in seen:
                continue
            seen.add(iid)
            self.tree.insert('', 'end', iid=iid, values=(r['name'], r['world'], '%.1f' % r['km'], r['hash']),
                             tags=('odd',) if i % 2 else ())
            if current and r['hash'] == current['hash'] and r['world_no'] == current['world_no']:
                self.tree.selection_set(iid)
                self.tree.see(iid)
        if self.routes:
            self.route_count.config(text='%d of %d' % (len(rows), len(self.routes)) if text else '%d routes' % len(rows))
        elif self.route_count.cget('text') != 'reading routes...':
            self.route_count.config(text='')

    def _sort_by(self, key):
        self.sort_rev = not self.sort_rev if self.sort_key == key else False
        self.sort_key = key
        self._fill_routes()

    def _on_select(self, _):
        sel = self.tree.selection()
        if not sel:
            return
        world_no, name_hash, path = sel[0].split('|', 2)
        route = next((r for r in self.routes if r['hash'] == name_hash and r['world_no'] == world_no
                      and r.get('path', '') == path), None)
        if not route or route is self.route_info:
            return
        self._choose_route(route)

    def _choose_route(self, route):
        self.route_info = route
        self.v['route'].set(route['hash'] or route.get('path', ''))   # nameHash is unique: no clash between similar names
        self.route_title.config(text=route['name'])
        self.route_badge.config(text='%s  -  nameHash %s' % (route['world'], route['hash']))
        self._compute_profile(route)

    def _clear_route(self):
        self.route_info = None
        self.v['route'].set('')
        self.route_title.config(text='Pick a route')
        self.route_badge.config(text='')
        self.profile = None
        for key in self.stat:
            self.stat[key].config(text='-', foreground=TEXT)
        self._draw_profile()

    def _pick_route_xml(self):
        chosen = filedialog.askopenfilename(filetypes=[('Route XML', '*.xml'), ('All files', '*.*')])
        if not chosen:
            return
        chosen = os.path.normpath(chosen)
        world_no = (re.search(r'world(\d+)', chosen.replace('\\', '/')) or [None, None])[1]
        world = rp.WORLD_TO_COURSE[world_no][1] if rp and world_no in getattr(rp, 'WORLD_TO_COURSE', {}) else None
        self.tree.selection_remove(*self.tree.selection())
        self.route_info = {'name': os.path.basename(chosen), 'hash': '', 'world_no': world_no, 'world': world,
                           'path': chosen, 'file': True}
        self.v['route'].set(chosen)
        self.route_title.config(text=os.path.basename(chosen))
        self.route_badge.config(text='route XML - %s' % (world or 'unknown world (give the Course id)'))
        self._compute_profile(self.route_info)

    # ---------------------------------------------------------------- elevation profile
    def _compute_profile(self, route):
        self.profile = None
        for key in self.stat:
            self.stat[key].config(text='...', foreground=TEXT)
        self._draw_profile('computing the profile...')
        if not DIRECT:
            for key in self.stat:
                self.stat[key].config(text='-')
            self._draw_profile('profile not available with this version of routepacer.py')
            return
        token = id(route)
        assets_arg = self.v['assets'].get().strip() or None

        def work():
            try:
                data = route.get('data')
                if data is None:
                    with open(route['path'], 'rb') as f:
                        data = f.read()
                with RP_LOCK, contextlib.redirect_stdout(io.StringIO()):
                    info = rp.parse_route_xml(data.decode('utf-8-sig', 'replace'))
                    rp.close_loop(info)
                    road = rp.find_road_xml(route.get('world_no'), route.get('path'), assets_arg) if route.get('world_no') else None
                    slope_scale = rp.world_settings(road)[1] if road else None
                    poly = rp.Polyline(info.points, rp.y_units_per_meter(info, slope_scale))
                dist = list(poly.cum)
                elev = [poly.pts[i % poly.n].y / poly.y_units for i in range(len(dist))]
                low = min(elev)
                result = {'dist': dist, 'elev': [e - low for e in elev], 'length': poly.length,
                          'ascent': poly.ascent, 'closed': poly.closed}
                self.q.put(('profile', (token, result, None)))
            except (Exception, SystemExit) as exc:
                self.q.put(('profile', (token, None, str(exc) or type(exc).__name__)))
        threading.Thread(target=work, daemon=True).start()

    def _profile_ready(self, token, result, error):
        if self.route_info is None or id(self.route_info) != token:
            return                                   # another route was picked meanwhile
        if error or not result or result['length'] <= 0 or len(result['dist']) < 2:
            self.profile = None
            for key in self.stat:
                self.stat[key].config(text='-')
            self._draw_profile('profile not available' + (': %s' % error if error else ''))
            return
        self.profile = result
        result['max_grade'] = self._max_grade()
        self.stat['dist'].config(text='%.1f km' % (result['length'] / 1000))
        self.stat['asc'].config(text='%.0f m' % result['ascent'])
        self.stat['max'].config(text='%.1f %%' % result['max_grade'])
        self.stat['lap'].config(text='Loop' if result['closed'] else 'Open (the pacer jumps back to the start)',
                                foreground=TEXT if result['closed'] else WARN)
        self._draw_profile()

    def _elev_at(self, d):
        p = self.profile
        i = bisect.bisect_right(p['dist'], d)
        if i <= 0:
            return p['elev'][0]
        if i >= len(p['dist']):
            return p['elev'][-1]
        d0, d1 = p['dist'][i - 1], p['dist'][i]
        t = (d - d0) / (d1 - d0) if d1 > d0 else 0
        return p['elev'][i - 1] + t * (p['elev'][i] - p['elev'][i - 1])

    def _grade_at(self, d, window):
        length = self.profile['length']
        a, b = max(0.0, d - window / 2), min(length, d + window / 2)
        return (self._elev_at(b) - self._elev_at(a)) / (b - a) * 100 if b > a else 0.0

    def _max_grade(self):
        length = self.profile['length']
        if length < 100:
            return self._grade_at(length / 2, length)
        return max(self._grade_at(d, 100.0) for d in [50.0 + 25 * k for k in range(int((length - 100) // 25) + 1)])

    def _draw_profile(self, message=None):
        c = self.canvas
        c.delete('all')
        w, h = c.winfo_width(), c.winfo_height()
        left, right, top, bottom = 44, 10, 24, 22
        pw, ph = w - left - right, h - top - bottom
        if pw < 40 or ph < 20:
            return
        p = self.profile
        if not p:
            c.create_text(w / 2, h / 2, text=message or 'Pick a route to see its elevation profile', fill=MUTED, font=FONT)
            return
        top_elev = max(max(p['elev']), 10.0) * 1.1
        self.plot = (left, top, pw, ph, top_elev)
        x_of = lambda d: left + d / p['length'] * pw
        y_of = lambda e: top + ph - e / top_elev * ph
        m_per_px = p['length'] / pw
        window = max(80.0, m_per_px * 3)
        for px in range(pw + 1):
            d = px * m_per_px
            c.create_line(left + px, top + ph, left + px, y_of(self._elev_at(d)), fill=grade_color(self._grade_at(d, window)))
        outline = []
        for px in range(0, pw + 1, 2):
            outline += [left + px, y_of(self._elev_at(px * m_per_px))]
        if len(outline) >= 4:
            c.create_line(*outline, fill='#3a4152', width=1.5, smooth=True)
        c.create_line(left, top + ph, left + pw, top + ph, fill=LINE)
        for frac in (0, 0.5, 1):
            e = top_elev * frac
            c.create_text(left - 6, y_of(e), text='%.0f m' % e, anchor='e', fill=MUTED, font=('Segoe UI', 8))
        km = p['length'] / 1000
        step = next((s for s in (0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100) if km / s <= 10), 200)
        k = 0.0
        while k <= km + 1e-9:
            x = x_of(k * 1000)
            c.create_line(x, top + ph, x, top + ph + 4, fill=MUTED)
            c.create_text(x, top + ph + 12, text='%g' % round(k, 1), fill=MUTED, font=('Segoe UI', 8))
            k += step
        c.create_text(left + pw, top + ph + 12, text='km', anchor='e', fill=MUTED, font=('Segoe UI', 8))
        lx, ly = left + pw, 9
        for label, color in reversed((('downhill', GRADE_COLORS[0][1]), ('0-3%', GRADE_COLORS[1][1]),
                                      ('3-6%', GRADE_COLORS[2][1]), ('6-9%', GRADE_COLORS[3][1]), ('9%+', GRADE_COLORS[4][1]))):
            tid = c.create_text(lx, ly, text=label, anchor='e', fill=MUTED, font=('Segoe UI', 8))
            x0 = c.bbox(tid)[0]
            c.create_rectangle(x0 - 12, ly - 4, x0 - 4, ly + 4, fill=color, outline='')
            lx = x0 - 20

    def _hover_profile(self, event):
        c = self.canvas
        c.delete('hover')
        if not self.profile or not hasattr(self, 'plot'):
            return
        left, top, pw, ph, top_elev = self.plot
        if not left <= event.x <= left + pw:
            return
        p = self.profile
        d = (event.x - left) / pw * p['length']
        e = self._elev_at(d)
        y = top + ph - e / top_elev * ph
        c.create_line(event.x, top, event.x, top + ph, fill='#3a4152', dash=(2, 2), tags='hover')
        c.create_oval(event.x - 4, y - 4, event.x + 4, y + 4, fill=ACCENT, outline='white', width=2, tags='hover')
        text = 'km %.2f   %.0f m   %+.1f %%' % (d / 1000, e, self._grade_at(d, 100.0))
        anchor = 'w' if event.x < left + pw - 170 else 'e'
        tx = event.x + 10 if anchor == 'w' else event.x - 10
        tid = c.create_text(tx, top + 14, text=text, anchor=anchor, font=('Segoe UI Semibold', 9), fill=TEXT, tags='hover')
        x0, y0, x1, y1 = c.bbox(tid)
        bg = c.create_rectangle(x0 - 6, y0 - 3, x1 + 6, y1 + 3, fill='white', outline=LINE, tags='hover')
        c.tag_lower(bg, tid)

    # ================================================================ power
    def _wkg_values(self):
        values, seen = [], set()
        for w in split_wkg(self.v['wkg'].get()):
            key = '%g' % to_number(w) if to_number(w) is not None else w
            if key not in seen:                    # a repeated value would build the same pacer twice
                seen.add(key)
                values.append(w)
        return values

    def _chips_to_wkg(self):
        chip_numbers = [to_number(w) for w in WKG_CHIPS]
        values = [w for w in self._wkg_values()
                  if to_number(w) is None or not any(same_number(w, c) for c in chip_numbers)]
        values += [w for w in WKG_CHIPS if self.chip_vars[w].get()]
        values.sort(key=lambda x: to_number(x) if to_number(x) is not None else -1)
        self.v['wkg'].set(' '.join(values))

    def _update_all(self):
        if not hasattr(self, 'adv_label'):
            return
        values = self._wkg_values()
        for w, var in self.chip_vars.items():
            on = any(same_number(w, x) for x in values)
            if var.get() != on:
                var.set(on)
        given = to_number(self.v['weight'].get()) if self.v['weight'].get().strip() else None
        custom = self.v['template'].get().strip()
        parts, bad = [], []
        for w in values:
            number = to_number(w)
            if number is None or number <= 0:
                bad.append(w)
                continue
            letter = self.v['letter'].get() if self.v['letter'].get() != 'Auto' else category(number)
            if given and given > 0:
                parts.append('%s W/kg: cat. %s, %.0f kg, ~%.0f W' % (w, letter, given, number * given))
            elif custom:
                parts.append('%s W/kg: cat. %s (weight of the template profile)' % (w, letter))
            else:
                weight = profile_weight(letter)
                parts.append('%s W/kg: cat. %s, %.0f kg, ~%.0f W' % (w, letter, weight, number * weight))
        if bad:
            text, color = 'Invalid W/kg value: %s' % ', '.join(bad), WARN
        elif parts:
            text, color = '   '.join(parts), MUTED
        else:
            text, color = 'Pick at least one W/kg value', WARN
        self.wkg_preview.config(text=text, foreground=color)
        n = self._changed_advanced()
        self.adv_label.config(text='%d option%s changed' % (n, '' if n == 1 else 's') if n else "using the script's defaults",
                              foreground=ACCENT_DARK if n else MUTED)

    # ================================================================ command line
    def _build_args(self, dry=False):
        g = lambda name: str(self.v[name].get()).strip()
        args = []
        info = self.route_info or {}
        route = g('route')
        if route:
            args += ['--route', route]
        if info.get('world') and not info.get('file') and not g('routes_dir'):
            args += ['--world', info['world']]      # the world of the chosen route, not the one in the box
        if self._wkg_values():
            args += ['--wkg'] + self._wkg_values()

        def opt(name):
            value = norm(g(name))
            if value and not same_number(value, default_of(name)):
                args.extend([flag_of(name), value])

        for name in ('weight', 'watts', 'height', 'first_name', 'last_name'):
            opt(name)
        if g('letter') in ('A', 'B', 'C', 'D'):
            args += ['--letter', g('letter')]
        if g('bike') == 'tt':
            args += ['--bike', 'tt']
        for name in ('climb_ratio', 'descent_ratio', 'slope_threshold'):
            opt(name)
        if self.v['slope_raw'].get():
            args.append('--slope-raw')
        crr = norm(g('crr').split()[0]) if g('crr') else ''
        if crr:
            args += ['--crr', crr]
        opt('cda')
        if g('traffic') in ('right', 'left'):
            args += ['--traffic', g('traffic')]
        for name in ('lane_position', 'lane', 'wander', 'course', 'start_distance', 'id', 'folder',
                     'assets', 'routes_dir', 'template', 'out', 'storage', 'compare'):
            opt(name)
        if self.v['peloton_on'].get() and g('peloton'):
            args += ['--peloton', g('peloton')]
        if SCRIPT_FLAGS:                             # leave out what this version of the script does not accept
            kept, skip = [], False
            for a in args:
                if a.startswith('--'):
                    skip = a not in SCRIPT_FLAGS
                if not skip:
                    kept.append(a)
            args = kept
        if g('extra'):
            try:
                args += split_extra(g('extra'))
            except ValueError:
                pass
        if dry:
            args.append('--dry-run')
        return args

    def _copy_command(self):
        self.clipboard_clear()
        self.clipboard_append(command_text(self._build_args()))
        self._set_status('Command copied')

    def _validate(self):
        err = lambda text: messagebox.showerror('RoutePacer', text) and False
        if not self.v['route'].get().strip():
            messagebox.showwarning('RoutePacer', 'Pick a route in the list (or a route XML).')
            return False
        info = self.route_info or {}
        if info.get('file') and not os.path.isfile(info['path']):
            return err('The route file no longer exists:\n%s' % info['path'])
        if info.get('file') and not info.get('world') and not self.v['course'].get().strip():
            return err('The world of this XML cannot be told from its path (there is no "worldN" in it).\n'
                       'Give the Course id in Advanced options > Other.')
        values = self._wkg_values()
        if not values or not all((to_number(w) or 0) > 0 for w in values):
            return err('W/kg: pick a value or type positive numbers separated by spaces (e.g. 2.5 3.5).')
        for name, label in FLOATS.items():
            value = self.v[name].get().strip()
            if not value:
                continue
            number = to_number(value)
            if number is None:
                return err('Invalid %s: "%s"' % (label.lower(), value))
            if name in POSITIVE and number <= 0:
                return err('%s must be greater than zero.' % label)
            if name in ('lane', 'wander', 'start_distance') and number < 0:
                return err('%s cannot be negative.' % label)
        for name, label in INTS.items():
            value = self.v[name].get().strip()
            if name == 'peloton' and not self.v['peloton_on'].get():
                continue
            if value and not re.fullmatch(r'-?\d+', value):
                return err('%s must be a whole number: "%s"' % (label, value))
        if self.v['peloton_on'].get() and int(self.v['peloton'].get().strip() or 0) < 1:
            return err('The peloton needs at least 1 bot.')
        crr = self.v['crr'].get().split()[0] if self.v['crr'].get().strip() else ''
        if crr and not (to_number(crr) or 0) > 0:
            return err('Crr must be a positive number (e.g. 0.004).')
        folder = self.v['folder'].get().strip()
        if folder and any(ch in folder for ch in BAD_FOLDER_CHARS):
            return err('The folder name cannot contain any of these characters: %s' % ' '.join(BAD_FOLDER_CHARS))
        if len(values) > 1 and (folder or self.v['id'].get().strip()):
            return err('Folder name and Player id only work with a single W/kg.')
        for name in ('template', 'compare'):
            path = self.v[name].get().strip()
            if path and not os.path.exists(path):
                return err('File not found: %s' % path)
        if self.v['extra'].get().strip():
            try:
                split_extra(self.v['extra'].get())
            except ValueError as exc:
                return err('Invalid extra arguments: %s' % exc)
        return True

    # ================================================================ running
    def _run(self, dry):
        if self.proc or not self._validate():
            return
        if not os.path.isfile(ROUTEPACER):
            messagebox.showerror('RoutePacer', 'routepacer.py not found in %s' % SCRIPT_DIR)
            return
        args = self._build_args(dry)
        self.dry, self.stopped, self.pending_cat = dry, False, None
        self.run_rows = []
        self._log(command_text(args), 'cmd')
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        try:
            self.proc = subprocess.Popen([python_for_child(), '-u', ROUTEPACER] + args, cwd=SCRIPT_DIR,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, encoding='utf-8', errors='replace', creationflags=flags,
                                         env=dict(os.environ, PYTHONIOENCODING='utf-8'))
        except OSError as exc:
            self._log('Cannot start routepacer.py: %s' % exc, 'err')
            return
        self._save_settings()
        self._busy(True, 'Dry run...' if dry else 'Building...')

        def read(proc):
            for line in proc.stdout:
                self.q.put(('out', line.rstrip('\n')))
            self.q.put(('done', proc.wait()))
        threading.Thread(target=read, args=(self.proc,), daemon=True).start()

    def _stop(self):
        if self.proc:
            self.stopped = True
            self.proc.terminate()

    def _busy(self, busy, text):
        for b in (self.btn_run, self.btn_dry):
            b.configure(state='disabled' if busy else 'normal')
        self.btn_stop.configure(state='normal' if busy else 'disabled')
        if busy:
            self.progress.pack(side='left', padx=12)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()
        self._set_status(text)

    def _set_status(self, text, color=MUTED):
        self.status.config(text=text, foreground=color)

    def _finished(self, code):
        self.proc = None
        for iid in self.run_rows:                   # rows that never got to "written to"
            values = list(self.results.item(iid, 'values'))
            if values[5] == 'building...':
                values[5] = 'stopped' if self.stopped else 'not written (error)'
                self.results.item(iid, values=values, tags=('bad',))
        if self.stopped:
            self._log('Stopped by the user', 'err')
            self._busy(False, 'Stopped')
        elif code == 0:
            self._log('Done', 'ok')
            self._busy(False, 'Dry run done' if self.dry else 'RoboPacer built - restart the zoffline server')
        else:
            self._log('Failed (exit code %s)' % code, 'err')
            self._busy(False, 'Error - see the "Script output" tab')
            self._set_status('Error - see the "Script output" tab', '#c0392b')
            self.tabs.select(1)
        self._refresh_pacers()

    def _pump(self):
        if self.closing:
            return
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == 'log':
                    self._log(payload)
                elif kind == 'out':
                    self._log(payload)
                    self._parse_result(payload)
                elif kind == 'done':
                    self._finished(payload)
                elif kind == 'routes':
                    self._routes_ready(*payload)
                elif kind == 'profile':
                    self._profile_ready(*payload)
        except queue.Empty:
            pass
        self.after(80, self._pump)

    def _routes_ready(self, request, routes, error):
        if request != self.list_request:
            return                                    # answer to an older request (the world changed meanwhile)
        self.btn_reload.configure(state='normal')
        self.routes = routes
        info = self.route_info
        if info and not info.get('file') and not any(r['hash'] == info['hash'] and r['world_no'] == info['world_no']
                                                     for r in routes):
            self._clear_route()                      # the chosen route is not in the new list
        if error:
            self.route_count.config(text='')
            self._log('Cannot list the routes: %s' % error, 'err')
            self._log('Tip: give the Zwift assets folder (or a folder of extracted XMLs) in Advanced options > Folders.', 'warn')
            self._set_status('No routes found', WARN)
            self.tabs.select(1)
        self._fill_routes()

    def _parse_result(self, line):
        m = re.match(r'category (\w), ([\d.]+) kg, (\d+)/(\d+)/(\d+) W', line)
        if m:
            self.pending_cat = m.groups()
            return
        m = re.match(r'(.+): id (\d+), (\d+) states, lap \d+ s \((\d+:\d+)\), average ([\d.]+) km/h', line)
        if m:
            folder, _, _, lap, speed = m.groups()
            cat = self.pending_cat or ('', '', '', '', '')
            self.pending_cat = None
            power = '%s / %s / %s W' % cat[2:5] if cat[2] else ''
            state = 'dry run (not written)' if self.dry else 'building...'
            iid = self.results.insert('', 0, values=(folder, cat[0], power, lap, '%s km/h' % speed, state),
                                      tags=('dry',) if self.dry else ())
            self.run_rows.append(iid)
            self.tabs.select(0)
            return
        if line.strip().startswith('written to') and self.run_rows:
            iid = self.run_rows[-1]
            values = list(self.results.item(iid, 'values'))
            values[5] = 'written'
            self.results.item(iid, values=values, tags=('ok',))
        elif 'peloton of' in line and 'registered' in line and self.run_rows:
            iid = self.run_rows[-1]
            values = list(self.results.item(iid, 'values'))
            values[5] += ' + peloton'
            self.results.item(iid, values=values)

    def _log(self, text, tag=None):
        if tag is None:
            low = text.lower()
            tag = ('err' if any(k in low for k in ('error', 'traceback', 'not found', 'cannot', 'failed')) else
                   'warn' if any(k in low for k in ('warning', 'note:', 'open route', 'tip:')) else
                   'ok' if 'written to' in low or 'restart the server' in low else None)
        self.log.insert('end', text + '\n', tag)
        self.log.see('end')

    # ================================================================ existing pacers
    def _out_dir(self):
        return self.v['out'].get().strip() or ROBOPACERS_DIR

    def _schedule_pacer_refresh(self):
        if getattr(self, '_pacer_job', None):
            self.after_cancel(self._pacer_job)
        self._pacer_job = self.after(500, self._refresh_pacers)

    def _refresh_pacers(self):
        self._pacer_job = None
        self.pacers.delete(*self.pacers.get_children())
        bots = {}
        try:
            with open(os.path.join(self.v['storage'].get().strip() or STORAGE_DIR, 'peloton.txt'), encoding='utf-8') as f:
                for entry in json.load(f).get('pelotons', []):
                    if isinstance(entry, dict) and 'pacer' in entry:
                        bots[entry['pacer']] = entry.get('bots', '')
        except (OSError, ValueError, AttributeError):
            pass
        folder = self._out_dir()
        try:
            names = sorted(os.listdir(folder), key=str.lower) if os.path.isdir(folder) else []
        except OSError:
            names = []
        for name in names:
            path = os.path.join(folder, name)
            try:
                if os.path.isdir(path):
                    files = ', '.join(sorted(f for f in os.listdir(path) if f.endswith('.bin')))
                    self.pacers.insert('', 'end', iid=name, values=(name, bots.get(name, ''), files))
            except (OSError, tk.TclError):
                continue
        self.tabs.tab(2, text='Existing RoboPacers (%d)' % len(self.pacers.get_children()))

    def _open_pacer_folder(self):
        sel = self.pacers.selection()
        path = os.path.join(self._out_dir(), sel[0]) if sel else self._out_dir()
        if not os.path.isdir(path):
            messagebox.showinfo('RoutePacer', 'The folder %s does not exist yet (it is made with the first pacer).' % path)
            return
        if os.name == 'nt':
            os.startfile(path)
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path])


if __name__ == '__main__':
    App().mainloop()
