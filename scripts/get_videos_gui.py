"""Graphical interface for get_videos.py. Save it in the same folder as the script."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import get_videos as gv

SCRIPT = Path(gv.__file__).resolve()
LOGS = gv.ROOT / 'logs'
STATUS = LOGS / 'video-download-status.json'
MANIFEST = LOGS / 'video-manifest-source.json'
STATES = {'starting': 'Starting', 'checking': 'Checking files', 'downloading': 'Downloading',
          'complete': 'Complete', 'sample_complete': 'Sample complete',
          'incomplete': 'Incomplete', 'interrupted': 'Interrupted', 'error': 'Error'}
ON, OFF = '☑', '☐'


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('Zwift Video Downloader')
        self.geometry('900x720')
        self.minsize(760, 600)
        self.proc = None
        self.action = None
        self.cancelled = False
        self.started = 0
        self.output = queue.Queue()
        self.rides = []
        self.selected = set()
        self.files = {}  # cache: (route name, resolution) -> {key: size}

        self.resolution = tk.StringVar(value='1080p')
        self.all_routes = tk.BooleanVar(value=False)
        self.search = tk.StringVar()
        self.max_files = tk.StringVar()
        self.retries = tk.StringVar(value='4')
        self.rounds = tk.StringVar(value='1')
        self.status_text = tk.StringVar(value='Ready. Click "Load routes".')
        self.detail_text = tk.StringVar()
        self.selection_text = tk.StringVar()

        self.build()
        self.load_manifest()
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(200, self.poll)

    def build(self):
        main = ttk.Frame(self, padding=10)
        main.pack(fill='both', expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=3)
        main.rowconfigure(5, weight=2)

        top = ttk.Frame(main)
        top.grid(row=0, column=0, sticky='ew')
        self.load_button = ttk.Button(top, text='Load routes', command=lambda: self.start('list'))
        self.load_button.pack(side='left')
        ttk.Label(top, text='Resolution:').pack(side='left', padx=(15, 5))
        self.combo = ttk.Combobox(top, textvariable=self.resolution, values=['1080p'],
                                  width=8, state='readonly')
        self.combo.pack(side='left')
        self.combo.bind('<<ComboboxSelected>>', lambda _: self.refresh())
        ttk.Checkbutton(top, text='All routes', variable=self.all_routes,
                        command=self.refresh).pack(side='left', padx=15)
        ttk.Entry(top, textvariable=self.search, width=25).pack(side='right')
        ttk.Label(top, text='Filter:').pack(side='right', padx=5)
        self.search.trace_add('write', lambda *_: self.refresh())

        table = ttk.Frame(main)
        table.grid(row=1, column=0, sticky='nsew', pady=8)
        self.tree = ttk.Treeview(table, columns=('check', 'pretty', 'name', 'size'),
                                 show='headings', height=8)
        for col, text, width in (('check', '', 35), ('pretty', 'Route', 330),
                                 ('name', 'Manifest name', 250), ('size', 'Size', 90)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, stretch=col in ('pretty', 'name'),
                             anchor='e' if col == 'size' else 'w')
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<ButtonRelease-1>', self.click)
        self.tree.bind('<space>', lambda _: self.toggle(self.tree.selection()))
        ttk.Label(main, textvariable=self.selection_text).grid(row=2, column=0, sticky='w')

        options = ttk.LabelFrame(main, text='Options', padding=8)
        options.grid(row=3, column=0, sticky='ew', pady=8)
        for text, var in (('Max files (test):', self.max_files),
                          ('Retries:', self.retries), ('Retry rounds:', self.rounds)):
            ttk.Label(options, text=text).pack(side='left', padx=(0, 5))
            ttk.Entry(options, textvariable=var, width=6).pack(side='left', padx=(0, 20))
        self.cancel_button = ttk.Button(options, text='Cancel', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='right')
        self.download_button = ttk.Button(options, text='Download', command=lambda: self.start('download'))
        self.download_button.pack(side='right', padx=5)

        progress = ttk.Frame(main)
        progress.grid(row=4, column=0, sticky='ew')
        ttk.Label(progress, textvariable=self.status_text).pack(anchor='w')
        self.bar = ttk.Progressbar(progress, maximum=100)
        self.bar.pack(fill='x', pady=4)
        ttk.Label(progress, textvariable=self.detail_text).pack(anchor='w')

        self.log = ScrolledText(main, height=8, state='disabled', wrap='word')
        self.log.grid(row=5, column=0, sticky='nsew', pady=(8, 0))

    # Routes
    def load_manifest(self):
        """Use the manifest saved by the last run of the script, if any."""
        try:
            data = json.loads(MANIFEST.read_text('utf-8'))
            rides = [r for c in data['collections'] for r in c['rides']]
            resolutions = sorted({x['resolution'] for r in rides for x in r['resolutions']})
        except (OSError, ValueError, KeyError, TypeError):
            return
        self.rides = rides
        # Compute sizes once, without filesystem checks, so that clicks stay fast.
        # The script still validates every path before downloading.
        self.files = {}
        for ride in rides:
            for res in ride['resolutions']:
                cache = self.files.setdefault((ride['name'], res['resolution']), {})
                cache.update((f['key'], int(f['size'])) for f in gv.get_files(res))
        self.selected &= {r['name'] for r in rides}
        self.combo['values'] = resolutions
        if resolutions and self.resolution.get() not in resolutions:
            self.resolution.set(resolutions[-1])
        self.status_text.set(f'{len(rides)} routes loaded.')
        self.refresh()

    def is_checked(self, name):
        return self.all_routes.get() or name in self.selected

    def refresh(self):
        """Rebuild the list (after loading, filtering or changing resolution)."""
        self.tree.delete(*self.tree.get_children())
        term = self.search.get().casefold()
        for ride in self.rides:
            name, pretty = ride['name'], ride.get('pretty_name', '')
            files = self.files.get((name, self.resolution.get()))
            if files is None or (term not in name.casefold() and term not in pretty.casefold()):
                continue
            size = f'{sum(files.values()) / 1e9:.2f} GB'
            mark = ON if self.is_checked(name) else OFF
            self.tree.insert('', 'end', iid=name, values=(mark, pretty, name, size))
        self.update_total()

    def update_total(self):
        chosen = {}
        count = 0
        for ride in self.rides:
            files = self.files.get((ride['name'], self.resolution.get()))
            if files is not None and self.is_checked(ride['name']):
                count += 1
                chosen.update(files)  # shared files are counted only once
        self.selection_text.set(f'{count} route(s) checked, {sum(chosen.values()) / 1e9:.2f} GB')

    def click(self, event):
        # Only the checkbox column (#1) toggles the route.
        if (self.tree.identify_region(event.x, event.y) == 'cell'
                and self.tree.identify_column(event.x) == '#1'):
            row = self.tree.identify_row(event.y)
            if row:
                self.toggle((row,))

    def toggle(self, rows):
        if self.all_routes.get() or not rows:
            return
        self.selected.symmetric_difference_update(rows)
        for row in rows:
            self.tree.set(row, 'check', ON if row in self.selected else OFF)
        self.update_total()

    # Execution
    def arguments(self, action):
        if action == 'list':
            return ['--list']
        error = 'Retries and max files must be >= 1; retry rounds >= 0.'
        try:
            retries, rounds = int(self.retries.get()), int(self.rounds.get())
            maximum = int(self.max_files.get()) if self.max_files.get().strip() else None
        except ValueError:
            raise ValueError(error) from None
        if retries < 1 or rounds < 0 or (maximum is not None and maximum < 1):
            raise ValueError(error)
        args = [f'--resolution={self.resolution.get()}', f'--retries={retries}',
                f'--retry-rounds={rounds}']
        if self.all_routes.get():
            args.append('--all')
        else:
            # Only send routes available in the chosen resolution.
            names = [r['name'] for r in self.rides if r['name'] in self.selected
                     and (r['name'], self.resolution.get()) in self.files]
            if not names:
                raise ValueError('Check at least one route or "All routes".')
            args += [f'--route={n}' for n in names]
        if maximum:
            args.append(f'--max-files={maximum}')
        return args

    def start(self, action):
        if self.proc:
            return
        try:
            args = self.arguments(action)
        except ValueError as exc:
            messagebox.showwarning('Check the options', str(exc))
            return
        python = Path(sys.executable)
        if python.name.lower() == 'pythonw.exe':
            python = python.with_name('python.exe')
        self.started = time.time()
        try:
            self.proc = subprocess.Popen(
                [str(python), '-u', str(SCRIPT), *args],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace',
                env=dict(os.environ, PYTHONIOENCODING='utf-8'),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            messagebox.showerror('Failed to start', str(exc))
            return
        self.action = action
        self.cancelled = False
        threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()
        self.set_running(True)
        self.bar['value'] = 0
        self.detail_text.set('')
        self.status_text.set('Loading routes...' if action == 'list' else 'Starting...')

    def read_output(self, proc):
        for line in proc.stdout:
            self.output.put(line)
        proc.wait()
        self.output.put(None)  # end of output

    def set_running(self, running):
        for button in (self.load_button, self.download_button):
            button['state'] = 'disabled' if running else 'normal'
        self.cancel_button['state'] = 'normal' if running else 'disabled'

    def poll(self):
        lines, ended = [], False
        while not self.output.empty() and len(lines) < 500:
            line = self.output.get()
            if line is None:
                ended = True
                break
            lines.append(line)
        if lines:
            self.log['state'] = 'normal'
            self.log.insert('end', ''.join(lines))
            self.log.delete('1.0', 'end-2000l')  # limit the on-screen log size
            self.log.see('end')
            self.log['state'] = 'disabled'
        if self.proc and self.action == 'download':
            self.update_progress()
        if ended:
            self.finish()
        self.after(200, self.poll)

    def update_progress(self):
        try:
            if STATUS.stat().st_mtime < self.started - 1:
                return  # left over from a previous run
            s = json.loads(STATUS.read_text('utf-8'))
        except (OSError, ValueError):
            return
        total = s.get('total_bytes', 0)
        done = s.get('completed_bytes', 0) + s.get('current_bytes', 0)
        self.bar['value'] = 100 * done / total if total else 0
        self.status_text.set(f"{STATES.get(s.get('state'), s.get('state'))}: {s.get('current_file') or ''}")
        files = s.get('existing_files', 0) + s.get('downloaded_files', 0)
        self.detail_text.set(f"{files}/{s.get('files', 0)} files | {done / 1e9:.2f}/{total / 1e9:.2f} GB"
                             f" | errors: {s.get('errors', 0)}")

    def finish(self):
        code = self.proc.returncode
        self.proc = None
        self.set_running(False)
        if self.cancelled:
            self.status_text.set('Cancelled. The .part files were kept; click Download to resume.')
        elif code == 2:
            self.status_text.set('Could not start (is another download running?). See the log.')
        elif code != 0:
            self.status_text.set(f'Finished with an error (code {code}). See the log.')
        elif self.action == 'list':
            self.load_manifest()
        else:
            self.bar['value'] = 100
            self.status_text.set('Download complete.')

    def cancel(self):
        if not self.proc or self.proc.poll() is not None:
            return
        self.cancelled = True
        if os.name == 'nt':
            self.proc.terminate()  # safe: the script resumes from the .part files
        else:
            self.proc.send_signal(signal.SIGINT)  # same as Ctrl+C

    def close(self):
        if self.proc:
            if not messagebox.askyesno('Quit', 'An operation is in progress. Cancel it and quit?'):
                return
            self.cancel()
        self.destroy()


if __name__ == '__main__':
    App().mainloop()
