#!/usr/bin/env python3
"""
DeID by MiitHertz - desktop GUI for anon.py

Keep this file in the same folder as anon.py. All anonymization logic lives in
anon.py; this file only adds the window around it.

Workflow: the master folder is COPIED to an output folder first; anonymization
runs on the copy only. The original folder is never written to.

Requires: pydicom, pandas, tqdm, colorama (see requirements.txt). Tkinter ships
with Python, nothing else to install.
"""

from __future__ import annotations

import contextlib
import io
import os
import queue
import shutil
import subprocess
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

# High-DPI awareness on Windows must be set before the Tk window is created.
if sys.platform.startswith("win"):
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

# A windowed .exe (no console) has no stdout/stderr; give anon.py somewhere to print.
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anon  # noqa: E402  (the unchanged logic module)

# ----------------------------------------------------------------------------
# Palette (dark dashboard)
# ----------------------------------------------------------------------------
BG = "#0b111c"          # window background
BG_ALT = "#0e1622"      # header strip / status bar / table body
CARD = "#121b2b"        # card panels
BORDER = "#1e2a3d"      # card borders
FIELD = "#0d1420"       # entry fields
ROW_EVEN = "#101927"
ROW_ODD = "#0d1522"
SEL = "#16324a"         # selection highlight
TEXT = "#e8eef7"
MUTED = "#8fa3bd"
FAINT = "#5c718c"
ACCENT = "#22d3ee"      # cyan
ACCENT_DEEP = "#0e7490"
ACCENT_HOVER = "#16324a"
PRIMARY = "#2563eb"
PRIMARY_HOVER = "#3b82f6"
PURPLE = "#a78bfa"
OK = "#34d399"
ERR = "#f87171"
WARN = "#fbbf24"

# Same column order as anon.main(), minus anonym_id (duplicates subject_id).
COLUMN_ORDER = [
    "folder_name",
    "subject_id",
    "imaging_type",
    "imaging_set_folder",
    "patient_name",
    "patient_id",
    "patient_address",
    "accession_number",
    "path",
    "anonym_path",
    "status",
]


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
class ProgressAdapter:
    """tqdm-like object handed to anon.process_patient."""

    def __init__(self, on_update):
        self._on_update = on_update

    def update(self, n: int = 1) -> None:
        self._on_update(n)

    def set_postfix_str(self, s: str = "", refresh: bool = True) -> None:
        # anon.py puts ANSI colour codes in here; the GUI uses the ok flag instead.
        pass


class Tooltip:
    def __init__(self, widget: tk.Widget, text: str):
        self.widget = widget
        self.text = text
        self.tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _event=None) -> None:
        if self.tip or not self.text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(
            self.tip,
            text=self.text,
            bg="#111827",
            fg="#e8eef7",
            padx=9,
            pady=5,
            highlightthickness=1,
            highlightbackground="#1e2a3d",
        ).pack()

    def _hide(self, _event=None) -> None:
        if self.tip:
            self.tip.destroy()
            self.tip = None


def folder_size_bytes(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def count_files(path: Path) -> int:
    return sum(1 for p in path.rglob("*") if p.is_file())


# ----------------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("DeID by MiitHertz")
        self.configure(bg=BG)
        self.minsize(900, 600)
        self._center(1100, 720)

        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self._auto_output = ""
        self._row_index = {"scan": 0, "results": 0}

        self.var_root = tk.StringVar()
        self.var_output = tk.StringVar()
        self.var_status = tk.StringVar(value="Ready")
        self.var_path = tk.StringVar()
        self.var_progress = tk.StringVar(value="Idle")

        self._pick_fonts()
        self._setup_style()
        self._build()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)
        self._log("info", "Ready. Choose a master folder to begin. "
                          "The original folder is never modified — anonymization "
                          "runs on a copy.")

    # ------------------------------------------------------------------ setup
    def _center(self, w: int, h: int) -> None:
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(w, sw - 60), min(h, sh - 100)
        self.geometry(f"{w}x{h}+{(sw - w) // 2}+{max((sh - h) // 2 - 20, 0)}")

    def _pick_fonts(self) -> None:
        fams = set(tkfont.families())
        default = tkfont.nametofont("TkDefaultFont").actual("family")
        self.fam = next(
            (f for f in ("Segoe UI", "Helvetica Neue", "Arial") if f in fams), default
        )
        self.mono = next(
            (f for f in ("Consolas", "Menlo", "DejaVu Sans Mono") if f in fams),
            "Courier",
        )

    def _setup_style(self) -> None:
        fam = self.fam
        s = ttk.Style(self)
        s.theme_use("clam")

        s.configure(".", font=(fam, 10), background=BG, foreground=TEXT)
        s.configure("TFrame", background=BG)
        s.configure("TLabel", background=BG, foreground=TEXT)
        s.configure(
            "TEntry",
            padding=5,
            fieldbackground=FIELD,
            background=FIELD,
            foreground=TEXT,
            insertcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
        )
        s.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)])

        base = dict(
            padding=(14, 7),
            font=(fam, 10, "bold"),
            borderwidth=1,
            focusthickness=0,
            relief="flat",
        )
        s.configure(
            "Primary.TButton",
            background=PRIMARY,
            foreground="white",
            bordercolor=PRIMARY,
            **base,
        )
        s.map(
            "Primary.TButton",
            background=[
                ("disabled", "#17304f"),
                ("pressed", "#1d4ed8"),
                ("active", PRIMARY_HOVER),
            ],
            foreground=[("disabled", "#4a6a8f")],
            bordercolor=[("disabled", "#17304f")],
        )
        s.configure(
            "Outline.TButton",
            background=CARD,
            foreground=ACCENT,
            bordercolor=ACCENT_DEEP,
            **base,
        )
        s.map(
            "Outline.TButton",
            background=[("disabled", CARD), ("active", ACCENT_HOVER)],
            foreground=[("disabled", FAINT)],
            bordercolor=[("disabled", BORDER), ("active", ACCENT)],
        )
        small = dict(base, padding=(12, 5))
        s.configure(
            "Small.TButton",
            background=CARD,
            foreground=ACCENT,
            bordercolor=ACCENT_DEEP,
            **small,
        )
        s.map(
            "Small.TButton",
            background=[("disabled", CARD), ("active", ACCENT_HOVER)],
            foreground=[("disabled", FAINT)],
            bordercolor=[("disabled", BORDER), ("active", ACCENT)],
        )
        s.configure(
            "Link.TButton",
            background=BG,
            foreground=MUTED,
            bordercolor=BG,
            **dict(base, padding=(10, 6)),
        )
        s.map(
            "Link.TButton",
            background=[("active", CARD)],
            foreground=[("active", TEXT), ("disabled", FAINT)],
        )

        s.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=FIELD,
            background=ACCENT,
            bordercolor=BG,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=8,
        )

        s.configure(
            "Treeview",
            rowheight=26,
            background=BG_ALT,
            fieldbackground=BG_ALT,
            foreground=TEXT,
            borderwidth=0,
            font=(fam, 10),
        )
        s.configure(
            "Treeview.Heading",
            font=(fam, 9, "bold"),
            background=BG_ALT,
            foreground=MUTED,
            padding=(8, 4),
            relief="flat",
        )
        s.map("Treeview.Heading", background=[("active", BG_ALT)])
        s.map("Treeview", background=[("selected", SEL)],
              foreground=[("selected", TEXT)])

        # Tk 8.6.9 ignores row tag colours unless the default map is filtered.
        def fixed_map(option: str):
            return [
                e
                for e in s.map("Treeview", query_opt=option)
                if e[:2] != ("!disabled", "!selected")
            ]

        s.map(
            "Treeview",
            foreground=fixed_map("foreground"),
            background=fixed_map("background"),
        )

        # Flat notebook: dark tabs, cyan text when selected, no box borders.
        s.configure("TNotebook", background=BG, borderwidth=0,
                    tabmargins=(0, 4, 0, 0), tabposition="nw")
        s.configure(
            "TNotebook.Tab",
            padding=(16, 5),
            font=(fam, 10, "bold"),
            background=BG,
            foreground=MUTED,
            borderwidth=0,
            highlightthickness=0,
            focuscolor=BG,
        )
        s.map(
            "TNotebook.Tab",
            background=[("selected", BG), ("active", BG)],
            foreground=[("selected", ACCENT), ("active", TEXT)],
            bordercolor=[("selected", BG), ("active", BG)],
            lightcolor=[("selected", BG)],
            darkcolor=[("selected", BG)],
        )

        s.configure("Vertical.TScrollbar", background=CARD, troughcolor=BG_ALT,
                    bordercolor=BG_ALT, arrowcolor=FAINT)
        s.configure("Horizontal.TScrollbar", background=CARD, troughcolor=BG_ALT,
                    bordercolor=BG_ALT, arrowcolor=FAINT)

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        fam = self.fam

        # Header (dark strip). Badge on the same row as the title, right-aligned.
        header = tk.Frame(self, bg=BG_ALT)
        header.pack(fill="x")

        top = tk.Frame(header, bg=BG_ALT)
        top.pack(fill="x", padx=20, pady=(10, 0))
        icon = tk.Canvas(top, width=30, height=30, bg=BG_ALT, highlightthickness=0)
        icon.create_oval(3, 3, 27, 27, fill=PRIMARY, outline=PRIMARY_HOVER, width=2)
        icon.create_polygon(10, 15, 15, 10, 20, 15, 15, 20, fill=TEXT, outline="")
        icon.pack(side="left")
        tk.Label(
            top, text="DEID  ·  by MiitHertz", bg=BG_ALT, fg=TEXT,
            font=(fam, 15, "bold"),
        ).pack(side="left", padx=(12, 0))
        tk.Label(
            top, text="LOCAL · OFFLINE", bg=BG_ALT, fg=ACCENT,
            font=(fam, 9, "bold"), padx=12, pady=4,
            highlightthickness=1,
            highlightbackground=ACCENT_DEEP,
            highlightcolor=ACCENT_DEEP,
        ).pack(side="right")
        tk.Label(
            header,
            text="Anonymize MRI patient folders and keep an audit log — "
                 "your originals are never modified",
            bg=BG_ALT, fg=MUTED, font=(fam, 9),
        ).pack(anchor="w", padx=(62, 20), pady=(0, 8))

        # Status bar (packed before the body so it stays at the bottom)
        bar = tk.Frame(self, bg=BG_ALT)
        bar.pack(side="bottom", fill="x")
        self.status_dot = tk.Canvas(bar, width=9, height=9, bg=BG_ALT,
                                    highlightthickness=0)
        self._dot = self.status_dot.create_oval(1, 1, 8, 8, fill=FAINT, outline="")
        self.status_dot.pack(side="left", padx=(20, 0), pady=4)
        tk.Label(
            bar, textvariable=self.var_status, bg=BG_ALT, fg=MUTED,
            font=(fam, 9, "bold"),
        ).pack(side="left", padx=(7, 0), pady=4)
        tk.Label(
            bar, textvariable=self.var_path, bg=BG_ALT, fg=FAINT,
            font=(self.mono, 9),
        ).pack(side="right", padx=20, pady=4)

        body = ttk.Frame(self, padding=(18, 10, 18, 6))
        body.pack(fill="both", expand=True)

        # Card 1: folders
        card = tk.Frame(
            body, bg=CARD, highlightthickness=1, highlightbackground=BORDER
        )
        card.pack(fill="x")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=14, pady=8)
        inner.columnconfigure(1, weight=1)
        tk.Label(
            inner, text="01 · SELECT FOLDERS", bg=CARD, fg=ACCENT,
            font=(fam, 9, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        tk.Label(inner, text="Master root folder", bg=CARD, fg=MUTED,
                 font=(fam, 9)).grid(row=1, column=0, sticky="w", padx=(0, 12),
                                     pady=2)
        self.ent_root = ttk.Entry(inner, textvariable=self.var_root,
                                  font=(self.mono, 9))
        self.ent_root.grid(row=1, column=1, sticky="ew", pady=2)
        self.btn_browse = ttk.Button(
            inner, text="Browse…", style="Small.TButton", command=self._browse
        )
        self.btn_browse.grid(row=1, column=2, padx=(10, 0), pady=2)

        tk.Label(inner, text="Output folder", bg=CARD, fg=MUTED,
                 font=(fam, 9)).grid(row=2, column=0, sticky="w", padx=(0, 12),
                                     pady=2)
        self.ent_output = ttk.Entry(inner, textvariable=self.var_output,
                                    font=(self.mono, 9))
        self.ent_output.grid(row=2, column=1, sticky="ew", pady=2)
        self.btn_browse_out = ttk.Button(
            inner, text="Browse…", style="Small.TButton",
            command=self._browse_output,
        )
        self.btn_browse_out.grid(row=2, column=2, padx=(10, 0), pady=2)

        tk.Label(
            inner,
            text="The CSV audit log is saved inside the output folder as "
                 "anonymization_log.csv.",
            bg=CARD, fg=MUTED, font=(fam, 8, "italic"),
        ).grid(row=3, column=1, sticky="w", pady=(0, 2))

        # Actions row
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(10, 0))
        self.btn_scan = ttk.Button(
            actions, text="02  Scan / Preview", style="Outline.TButton",
            command=self._on_scan,
        )
        self.btn_scan.pack(side="left")
        self.btn_anon = ttk.Button(
            actions, text="03  Anonymize", style="Primary.TButton",
            command=self._on_anonymize,
        )
        self.btn_anon.pack(side="left", padx=(10, 0))

        self.btn_open_csv = ttk.Button(
            actions, text="Open CSV", style="Link.TButton", command=self._open_csv
        )
        self.btn_open_csv.pack(side="right")
        self.btn_open_folder = ttk.Button(
            actions, text="Open folder", style="Link.TButton",
            command=self._open_folder,
        )
        self.btn_open_folder.pack(side="right", padx=(0, 8))

        Tooltip(self.btn_scan, "Read-only preview of the master folder. Nothing is changed.")
        Tooltip(self.btn_anon, "Copies the master folder to the output folder, then "
                               "anonymizes the copy.")
        Tooltip(self.btn_open_csv, "Open the CSV audit log.")
        Tooltip(self.btn_open_folder, "Open the anonymized output folder.")

        # Stat cards
        stats = tk.Frame(body, bg=BG)
        stats.pack(fill="x", pady=(10, 0))
        self.st_patients = self._stat(stats, 0, "PATIENTS", ACCENT)
        self.st_files = self._stat(stats, 1, "DICOM FILES", PURPLE)
        self.st_ok = self._stat(stats, 2, "SUCCESSFUL", OK)
        self.st_fail = self._stat(stats, 3, "FAILED", ERR)

        # Progress
        prog = ttk.Frame(body)
        prog.pack(fill="x", pady=(8, 4))
        prog.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(
            prog, style="Accent.Horizontal.TProgressbar", mode="determinate",
            maximum=100,
        )
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(prog, textvariable=self.var_progress, foreground=MUTED,
                  font=(fam, 9)).grid(row=0, column=1, padx=(12, 0))

        # Tabs
        self.nb = ttk.Notebook(body)
        self.nb.pack(fill="both", expand=True, pady=(6, 0))

        wrap, self.tree_scan, self.empty_scan = self._make_tree(
            self.nb,
            [
                ("folder", "FOLDER", 230, "w", True),
                ("subject", "SUBJECT ID", 130, "w", False),
                ("layout", "LAYOUT", 110, "w", False),
                ("sets", "IMAGING SETS", 290, "w", True),
                ("count", "DICOM FILES", 100, "e", False),
            ],
            "Choose a folder and click Scan to preview patients",
        )
        self.nb.add(wrap, text="  Scan / Preview  ")

        wrap, self.tree_res, self.empty_res = self._make_tree(
            self.nb,
            [
                ("folder", "FOLDER", 220, "w", True),
                ("subject", "SUBJECT ID", 120, "w", False),
                ("files", "FILES", 80, "e", False),
                ("status", "STATUS", 130, "w", False),
                ("error", "ERROR", 360, "w", True),
            ],
            "Results appear here after you click Anonymize",
        )
        self.nb.add(wrap, text="  Anonymize results  ")
        self.tree_res.tag_configure("ok_even", background=ROW_EVEN, foreground=OK)
        self.tree_res.tag_configure("ok_odd", background=ROW_ODD, foreground=OK)
        self.tree_res.tag_configure("fail", background="#2a1215", foreground=ERR)

        logf = tk.Frame(self.nb, bg=BG)
        self.nb.add(logf, text="  Log  ")
        tools = tk.Frame(logf, bg=BG)
        tools.pack(fill="x", pady=(4, 2))
        ttk.Button(
            tools, text="Clear log", style="Small.TButton", command=self._clear_log
        ).pack(side="right")
        ttk.Button(
            tools, text="Copy log", style="Small.TButton", command=self._copy_log
        ).pack(side="right", padx=(0, 8))
        txtwrap = tk.Frame(logf, bg=BG)
        txtwrap.pack(fill="both", expand=True, pady=(0, 6))
        self.txt = tk.Text(
            txtwrap, wrap="word", font=(self.mono, 9), bg=BG_ALT, fg=TEXT,
            relief="flat", padx=10, pady=6, state="disabled",
            insertbackground=TEXT, selectbackground=SEL,
            highlightthickness=1, highlightbackground=BORDER,
        )
        ys = ttk.Scrollbar(txtwrap, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=ys.set)
        self.txt.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.txt.tag_configure("ts", foreground=FAINT)
        self.txt.tag_configure("info", foreground=TEXT)
        self.txt.tag_configure("ok", foreground=OK)
        self.txt.tag_configure("err", foreground=ERR)
        self.txt.tag_configure("warn", foreground=WARN)

        self._lockable = [
            self.ent_root, self.ent_output,
            self.btn_browse, self.btn_browse_out,
            self.btn_scan, self.btn_anon,
        ]

    def _stat(self, parent: tk.Frame, col: int, caption: str, color: str) -> tk.Label:
        f = tk.Frame(parent, bg=CARD, highlightthickness=1,
                     highlightbackground=BORDER)
        f.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0))
        parent.columnconfigure(col, weight=1, uniform="stat")
        edge = tk.Frame(f, bg=color, height=2)
        edge.pack(fill="x", side="top")
        value = tk.Label(
            f, text="–", bg=CARD, fg=color, font=(self.fam, 17, "bold")
        )
        value.pack(anchor="w", padx=12, pady=(5, 0))
        tk.Label(f, text=caption, bg=CARD, fg=MUTED,
                 font=(self.fam, 8, "bold")).pack(anchor="w", padx=12, pady=(0, 5))
        return value

    def _make_tree(self, parent, cols, empty_text):
        wrap = tk.Frame(parent, bg=BG_ALT, highlightthickness=1,
                        highlightbackground=BORDER)
        tree = ttk.Treeview(
            wrap, columns=[c[0] for c in cols], show="headings", selectmode="browse"
        )
        for key, head, width, anchor, stretch in cols:
            tree.heading(key, text=head, anchor=anchor)
            tree.column(key, width=width, minwidth=60, anchor=anchor, stretch=stretch)
        ys = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ys.set)
        tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        tree.tag_configure("even", background=ROW_EVEN)
        tree.tag_configure("odd", background=ROW_ODD)
        empty = tk.Label(
            tree, text=empty_text, bg=BG_ALT, fg=FAINT, font=(self.fam, 11)
        )
        empty.place(relx=0.5, rely=0.5, anchor="center")
        return wrap, tree, empty

    # --------------------------------------------------------------- utilities
    def _log(self, level: str, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.txt.config(state="normal")
        self.txt.insert("end", f"[{ts}] ", "ts")
        self.txt.insert("end", text + "\n", level)
        self.txt.see("end")
        self.txt.config(state="disabled")

    def _clear_log(self) -> None:
        self.txt.config(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.config(state="disabled")

    def _copy_log(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.txt.get("1.0", "end"))
        self.var_status.set("Log copied to clipboard")

    def _set_dot(self, colour: str) -> None:
        self.status_dot.itemconfigure(self._dot, fill=colour)

    def _set_busy(self, busy: bool, status: str | None = None) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for w in self._lockable:
            w.config(state=state)
        self.var_status.set(status or ("Working…" if busy else "Ready"))
        self._set_dot(ACCENT if busy else (OK if status and (
            "complete" in status or "Done" in status) else FAINT))

    def _clear_tree(self, tree: ttk.Treeview, key: str, empty: tk.Label) -> None:
        tree.delete(*tree.get_children())
        self._row_index[key] = 0
        empty.place(relx=0.5, rely=0.5, anchor="center")

    def _add_row(self, tree, key, empty, values, tag=None) -> None:
        empty.place_forget()
        i = self._row_index[key]
        self._row_index[key] = i + 1
        tree.insert("", "end", values=values,
                    tags=(tag or ("odd" if i % 2 else "even"),))
        tree.yview_moveto(1)

    def _default_output(self, root: Path) -> str:
        candidate = root.with_name(root.name + "_anonymized")
        if candidate.exists():
            candidate = root.with_name(
                f"{root.name}_anonymized_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            )
        return str(candidate)

    def _default_csv(self, output: Path) -> str:
        # Inside the output folder so users can find it with the anonymized data.
        return str(output / "anonymization_log.csv")

    def _get_root(self) -> Path | None:
        text = self.var_root.get().strip()
        if not text:
            messagebox.showwarning("No folder", "Please choose the master root folder first.")
            return None
        root = Path(text)
        if not root.is_dir():
            messagebox.showerror("Folder not found", f"This folder does not exist:\n\n{root}")
            return None
        return root.resolve()

    def _warn_wrong_level(self, root: Path) -> bool:
        """True if the user was warned about a patient-level folder and cancelled."""
        if anon.SUBJECT_ID_RE.search(root.name):
            go_on = messagebox.askyesno(
                "Check the selected folder",
                f'"{root.name}" looks like a single patient folder, not the master '
                "root folder.\n\nChoose its parent folder instead.\n\n"
                "Continue anyway?",
                icon="warning",
                default="no",
            )
            if not go_on:
                self._log("warn", f"Cancelled: {root.name} looks like a patient folder.")
                return True
            self._log("warn", f"Continuing anyway: {root.name} looks like a patient folder.")
        return False

    def _get_output(self, root: Path) -> Path | None:
        text = self.var_output.get().strip()
        if not text:
            text = self._default_output(root)
            self.var_output.set(text)
            self._auto_output = text
        out = Path(text).resolve()

        if out == root:
            messagebox.showerror(
                "Invalid output folder",
                "The output folder must be different from the master folder.",
            )
            return None
        if out == root.parent:
            messagebox.showerror(
                "Invalid output folder",
                "The output folder must not be the parent of the master folder.",
            )
            return None
        if root in out.parents:
            messagebox.showerror(
                "Invalid output folder",
                "The output folder is inside the master folder.\n\nChoose a "
                "location outside it, so the copy is not mixed with the originals.",
            )
            return None
        if out.parent == root.parent and out.name == root.name:
            messagebox.showerror(
                "Invalid output folder",
                "The output folder is the same as the master folder.",
            )
            return None
        if out.exists() and any(out.iterdir()):
            messagebox.showerror(
                "Output folder not empty",
                f"The output folder already exists and is not empty:\n\n{out}\n\n"
                "Pick a new name (or delete the old copy) so the two are not mixed.",
            )
            return None
        return out

    def _get_csv(self, output: Path) -> Path:
        return Path(self._default_csv(output)).resolve()

    def _resolve_csv_conflict(self, csv_path: Path) -> Path | None:
        """3-way dialog if the CSV exists. Yes=new timestamped file, No=overwrite,
        Cancel=None (abort)."""
        if not csv_path.is_file():
            return csv_path
        answer = messagebox.askyesnocancel(
            "CSV already exists",
            f"This audit log already exists:\n\n{csv_path}\n\n"
            "Yes = save as a new file with a timestamp\n"
            "No = overwrite it\nCancel = abort",
            icon="warning",
            default="yes",
        )
        if answer is None:
            return None
        if answer:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            csv_path = csv_path.with_name(f"{csv_path.stem}_{stamp}{csv_path.suffix}")
        return csv_path

    def _check_disk_space(self, root: Path, out: Path) -> str | None:
        """Returns an error message, or None if there is enough room."""
        size = folder_size_bytes(root)
        try:
            free = shutil.disk_usage(out.anchor).free
        except Exception as exc:
            return f"Could not check free disk space on the output drive:\n{exc}"
        headroom = 512 * 1024 * 1024  # 512 MB margin for filesystem overhead
        if size + headroom > free:
            return (
                "Not enough disk space on the output drive.\n\n"
                f"Needed:  {size / 1e9:.2f} GB (+0.5 GB margin)\n"
                f"Free:    {free / 1e9:.2f} GB\n\n"
                "Free up space or pick another output drive."
            )
        return None

    def _reset_progress(self, text: str = "Idle") -> None:
        self.progress.stop()
        self.progress.config(mode="determinate", value=0)
        self.var_progress.set(text)

    # -------------------------------------------------------------- file pickers
    def _browse(self) -> None:
        d = filedialog.askdirectory(
            title="Select master root folder",
            initialdir=self.var_root.get() or str(Path.home()),
        )
        if not d:
            return
        d = os.path.normpath(d)
        self.var_root.set(d)
        self.var_path.set(d)
        if not self.var_output.get().strip() or self.var_output.get() == self._auto_output:
            self._auto_output = self._default_output(Path(d))
            self.var_output.set(self._auto_output)
        self._log("info", f"Selected folder: {d}")

    def _browse_output(self) -> None:
        d = filedialog.askdirectory(
            title="Select output folder (will be created if needed)",
            initialdir=self.var_output.get() or self.var_root.get() or str(Path.home()),
        )
        if not d:
            return
        d = os.path.normpath(d)
        self.var_output.set(d)

    def _open_path(self, path: Path) -> None:
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except Exception as exc:
            messagebox.showerror("Could not open", f"{path}\n\n{exc}")

    def _open_folder(self) -> None:
        text = self.var_output.get().strip()
        if text and Path(text).is_dir():
            self._open_path(Path(text))
        else:
            messagebox.showinfo(
                "No output yet", "The output folder does not exist yet. Run Anonymize first."
            )

    def _open_csv(self) -> None:
        out_text = self.var_output.get().strip()
        if out_text:
            csv_candidate = Path(self._default_csv(Path(out_text)))
            if csv_candidate.is_file():
                self._open_path(csv_candidate)
                return
        messagebox.showinfo("No CSV yet", "The CSV log does not exist yet. Run Anonymize first.")

    # ------------------------------------------------------------------ actions
    def _on_scan(self) -> None:
        root = self._get_root()
        if not root:
            return
        if self._warn_wrong_level(root):
            return
        self._clear_tree(self.tree_scan, "scan", self.empty_scan)
        for lbl in (self.st_patients, self.st_files, self.st_ok, self.st_fail):
            lbl.config(text="–")
        self.nb.select(0)
        self.var_path.set(str(root))
        self._log("info", f"Scanning {root}")
        self._set_busy(True, "Scanning…")
        self._set_dot(ACCENT)
        self.progress.config(mode="indeterminate")
        self.progress.start(12)
        self.var_progress.set("Scanning…")
        threading.Thread(target=self._scan_worker, args=(root,), daemon=True).start()

    def _on_anonymize(self) -> None:
        root = self._get_root()
        if not root:
            return
        if self._warn_wrong_level(root):
            return
        out = self._get_output(root)
        if not out:
            return
        csv_path = self._get_csv(out)
        if not csv_path:
            return
        csv_path = self._resolve_csv_conflict(csv_path)
        if csv_path is None:
            self._log("warn", "Anonymization cancelled before copying (CSV conflict).")
            return
        space_error = self._check_disk_space(root, out)
        if space_error:
            messagebox.showerror("Not enough disk space", space_error)
            self._log("err", space_error.replace("\n\n", " "))
            return

        ok = messagebox.askyesno(
            "Confirm anonymization",
            "Your original folder will NOT be modified.\n\n"
            f"Anonymized copies will be written to:\n{out}\n\n"
            "The CSV audit log (with the original patient identifiers) will be "
            f"saved to:\n{csv_path}\n\nContinue?",
            icon="info",
            default="no",
        )
        if not ok:
            return

        self._clear_tree(self.tree_res, "results", self.empty_res)
        self.st_ok.config(text="0")
        self.st_fail.config(text="0")
        self.nb.select(1)
        self.var_path.set(str(out))
        self._log("info", f"Anonymizing copy of {root}")
        self._log("info", f"Output folder: {out}")
        self._log("info", f"CSV audit log: {csv_path}")
        self._set_busy(True, "Copying files…")
        self._set_dot(ACCENT)
        self.progress.config(mode="determinate", value=0)
        self.var_progress.set("Preparing copy…")
        threading.Thread(
            target=self._anonymize_worker, args=(root, out, csv_path), daemon=True
        ).start()

    def _on_close(self) -> None:
        if self.busy and not messagebox.askyesno(
            "Job running", "A job is still running. Quit anyway?", icon="warning", default="no"
        ):
            return
        self.destroy()

    # ------------------------------------------------------------ worker threads
    def _scan_worker(self, root: Path) -> None:
        try:
            skipped = [
                p for p in root.iterdir()
                if p.is_dir() and not p.name.startswith(".")
                and anon.looks_like_anonym_id_folder(p.name)
            ]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                folders = anon.discover_patient_folders(root)
            for line in buf.getvalue().splitlines():
                self.q.put(("log", "warn", line))

            rows, total = [], 0
            for pf in folders:
                files = anon.collect_dicom_files(pf)
                flat = any(f.parent == pf for f in files)
                sub = any(f.parent != pf for f in files)
                if not files:
                    layout = "no DICOM"
                elif flat and sub:
                    layout = "mixed"
                elif flat:
                    layout = "flat"
                else:
                    layout = "subfolders"
                sets = sorted({
                    anon.imaging_type_from_folder(f.parent.name)
                    for f in files if f.parent != pf
                })
                rows.append((
                    pf.name,
                    anon.subject_id_from_folder(pf.name),
                    layout,
                    ", ".join(sets) or "—",
                    len(files),
                ))
                total += len(files)
            self.q.put(("scan_done", rows, total, len(skipped)))
        except Exception:
            self.q.put(("error", "Scan failed", traceback.format_exc()))

    def _copy_worker(self, src: Path, dst: Path, total_files: int) -> tuple[bool, str]:
        """Copy src -> dst with progress. Returns (ok, error_text)."""
        copied = 0
        try:
            dst.mkdir(parents=True, exist_ok=True)
            for item in src.rglob("*"):
                if item.is_dir():
                    continue
                rel = item.relative_to(src)
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
                copied += 1
                if copied % 20 == 0 or copied == total_files:
                    self.q.put(("copy_progress", copied, total_files))
            return True, ""
        except Exception:
            return False, traceback.format_exc()

    def _anonymize_worker(self, root: Path, out: Path, csv_path: Path) -> None:
        try:
            total_files = count_files(root)
            self.q.put(("phase", "Copying files…", total_files))
            ok, err = self._copy_worker(root, out, total_files)
            if not ok:
                # remove the partial copy; the original is untouched
                try:
                    shutil.rmtree(out, ignore_errors=True)
                except Exception:
                    pass
                self.q.put(("error", "Copying failed (nothing was modified)",
                            err + "\n\nThe partial output folder was deleted."))
                return
            self.q.put(("log", "ok",
                        f"Copied {total_files} file(s) to {out}."))

            # Anonymize the COPY only — master_root is now the output folder.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                folders = anon.discover_patient_folders(out)
            for line in buf.getvalue().splitlines():
                self.q.put(("log", "warn", line))
            if not folders:
                self.q.put(("log", "warn", "No patient folders found in the copy."))
                self.q.put(("box", "warning", "No patients",
                            f"No patient folders found under:\n\n{out}"))
                self.q.put(("finished",))
                return

            total = sum(len(anon.collect_dicom_files(f)) for f in folders)
            n_pat = len(folders)
            self.q.put(("log", "info",
                        f"Patients found: {n_pat}, DICOM files: {total}. "
                        "Tag overwrite ID: subject_id from patient folder."))
            self.q.put(("phase", f"Anonymizing… ({total} DICOM files)", total))

            all_rows: list[dict] = []
            results: list[tuple[str, bool, str | None]] = []
            state = {"done": 0}

            for idx, pf in enumerate(folders):
                def bump(n: int = 1, idx=idx, name=pf.name) -> None:
                    state["done"] += n
                    self.q.put(("progress", state["done"], total, idx, n_pat, name))

                self.q.put(("progress", state["done"], total, idx, n_pat, pf.name))
                try:
                    rows, ok_flag, err = anon.process_patient(out, pf, ProgressAdapter(bump))
                except Exception as exc:  # keep going with the next patient
                    rows, ok_flag, err = [], False, str(exc)
                    self.q.put(("log", "err", traceback.format_exc()))
                all_rows.extend(rows)
                results.append((pf.name, ok_flag, err))
                self.q.put((
                    "result", pf.name, anon.subject_id_from_folder(pf.name),
                    len(rows), ok_flag, err or "",
                ))

            # CSV: same columns as anon.main(), minus anonym_id.
            df = pd.DataFrame(all_rows)
            existing = [c for c in COLUMN_ORDER if c in df.columns]
            extra = [c for c in df.columns if c not in existing and c != "anonym_id"]
            df = df[existing + extra]
            saved_to = csv_path
            try:
                df.to_csv(csv_path, index=False)
            except Exception as exc:
                saved_to = Path.home() / f"{out.name}_log_backup.csv"
                df.to_csv(saved_to, index=False)
                self.q.put(("log", "err",
                            f"Could not write {csv_path}: {exc}\n"
                            f"Saved a fallback copy to {saved_to} instead."))

            successful = sum(1 for _, ok_flag, _ in results if ok_flag)
            failed = len(results) - successful
            self.q.put(("done_anon", successful, failed, len(results), len(df),
                        str(saved_to)))
        except Exception:
            self.q.put(("error", "Anonymization failed", traceback.format_exc()))

    # ------------------------------------------------------------ queue handling
    def _poll(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                try:
                    self._handle(msg)
                except Exception:
                    self._log("err", traceback.format_exc())
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _handle(self, msg: tuple) -> None:
        kind = msg[0]

        if kind == "log":
            self._log(msg[1], msg[2])

        elif kind == "phase":
            self.var_progress.set(msg[1])
            if msg[2]:
                self.progress.config(maximum=msg[2], value=0)

        elif kind == "copy_progress":
            _, copied, total = msg
            if total:
                self.progress.config(value=int(copied * 100 / total))
            self.var_progress.set(f"Copying files… {copied}/{total}")

        elif kind == "progress":
            _, done, total, idx, n_pat, name = msg
            pct = int(done * 100 / total) if total else 100
            self.progress.config(value=pct)
            self.var_progress.set(f"{pct}%  ·  {name}  ({idx + 1}/{n_pat})")

        elif kind == "scan_done":
            _, rows, total, skipped = msg
            self._reset_progress("Idle")
            for r in rows:
                self._add_row(self.tree_scan, "scan", self.empty_scan, r)
            self.st_patients.config(text=str(len(rows)))
            self.st_files.config(text=str(total))
            self._log("ok", f"Scan complete: {len(rows)} patient folder(s), {total} DICOM file(s).")
            if skipped:
                self._log("warn", f"{skipped} hashed root folder(s) skipped.")
            self._set_busy(False, f"Scan complete · {len(rows)} patient(s), {total} file(s)"
                           + (f" · {skipped} hashed folder(s) skipped" if skipped else ""))
            self._set_dot(OK)
            if not rows:
                messagebox.showwarning(
                    "No patients", "No patient folders were found in this folder."
                )

        elif kind == "result":
            _, folder, subject, files, ok, err = msg
            if ok:
                tag = "ok_odd" if self._row_index["results"] % 2 else "ok_even"
                status = "✔ Successful"
            else:
                tag = "fail"
                status = "✖ Fail"
            self._add_row(self.tree_res, "results", self.empty_res,
                          (folder, subject, files, status, err), tag)
            self._log("ok" if ok else "err",
                      f"{folder} → {subject}: {status}" + (f" — {err}" if err else ""))
            done_ok = sum(
                1 for i in self.tree_res.get_children()
                if str(self.tree_res.item(i, "values")[3]).startswith("✔")
            )
            total_rows = len(self.tree_res.get_children())
            self.st_ok.config(text=str(done_ok))
            self.st_fail.config(text=str(total_rows - done_ok))

        elif kind == "done_anon":
            _, successful, failed, n, total_rows, csv_path = msg
            self.progress.config(value=100)
            self.var_progress.set("100%  ·  done")
            self.st_patients.config(text=str(n))
            self.st_files.config(text=str(total_rows))
            self.st_ok.config(text=str(successful))
            self.st_fail.config(text=str(failed))
            summary = f"Summary: {successful} Successful, {failed} Fail (of {n} patients)"
            self._log("ok" if not failed else "warn", summary)
            self._log("info", f"Total DICOM rows: {total_rows}")
            self._log("info", f"Audit log saved to: {csv_path}")
            self._set_busy(False, "Done · " + summary.replace("Summary: ", ""))
            self._set_dot(OK if not failed else ERR)
            messagebox.showinfo(
                "Anonymization finished",
                f"{summary}\n\nTotal DICOM rows: {total_rows}\n\nAudit log:\n{csv_path}",
            )

        elif kind == "box":
            _, level, title, text = msg
            {"warning": messagebox.showwarning, "error": messagebox.showerror}.get(
                level, messagebox.showinfo
            )(title, text)

        elif kind == "finished":
            self._reset_progress("Idle")
            self._set_busy(False)

        elif kind == "error":
            _, title, tb = msg
            self._log("err", f"{title}\n{tb}")
            self._reset_progress("Idle")
            self._set_busy(False, title)
            self._set_dot(ERR)
            self.nb.select(2)
            messagebox.showerror(title, tb.strip().splitlines()[-1] + "\n\nSee the Log tab for details.")


def main() -> int:
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
