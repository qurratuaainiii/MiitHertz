#!/usr/bin/env python3
"""
NullPulse by MiitHertz - desktop GUI (PySide6) for anon.py

Keep this file in the same folder as anon.py. All anonymization logic lives in
anon.py; this file only adds the window around it.

Workflow: the master folder is COPIED to an output folder first; anonymization
runs on the copy only. The original folder is never written to.

Requires: pydicom, pandas, tqdm, colorama, PySide6 (see requirements.txt).
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

# A windowed .exe (no console) has no stdout/stderr; give anon.py somewhere to print.
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

import pandas as pd
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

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
# Helpers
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


def open_in_os(path: Path) -> None:
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        QMessageBox.critical(None, "Could not open", f"{path}\n\n{exc}")


# ----------------------------------------------------------------------------
# Worker threads (same logic as the Tkinter version — anon.py unchanged)
# ----------------------------------------------------------------------------
class ScanWorker(QThread):
    done = Signal(object, int, int)      # rows, total files, skipped
    failed = Signal(str, str)            # title, traceback
    log = Signal(str, str)               # level, text

    def __init__(self, root: Path, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self) -> None:
        try:
            skipped = [
                p for p in self.root.iterdir()
                if p.is_dir() and not p.name.startswith(".")
                and anon.looks_like_anonym_id_folder(p.name)
            ]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                folders = anon.discover_patient_folders(self.root)
            for line in buf.getvalue().splitlines():
                self.log.emit("warn", line)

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
            self.done.emit(rows, total, len(skipped))
        except Exception:
            self.failed.emit("Scan failed", traceback.format_exc())


class AnonymizeWorker(QThread):
    phase = Signal(str, int)                 # label, total units (0 = unknown)
    copy_progress = Signal(int, int)         # copied, total
    progress = Signal(int, int, int, int, str)  # done, total, patient index, n_patients, name
    log = Signal(str, str)                   # level, text
    result = Signal(str, str, int, bool, str)  # folder, subject, files, ok, err
    finished_ok = Signal(int, int, int, int, str)  # ok, fail, patients, rows, csv
    failed = Signal(str, str)                # title, traceback
    box = Signal(str, str, str)              # level, title, text

    def __init__(self, root: Path, out: Path, csv_path: Path, parent=None):
        super().__init__(parent)
        self.root = root
        self.out = out
        self.csv_path = csv_path

    def _copy_worker(self, total_files: int) -> tuple[bool, str]:
        copied = 0
        try:
            self.out.mkdir(parents=True, exist_ok=True)
            for item in self.root.rglob("*"):
                if item.is_dir():
                    continue
                rel = item.relative_to(self.root)
                target = self.out / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
                copied += 1
                if copied % 20 == 0 or copied == total_files:
                    self.copy_progress.emit(copied, total_files)
            return True, ""
        except Exception:
            return False, traceback.format_exc()

    def run(self) -> None:
        try:
            total_files = count_files(self.root)
            self.phase.emit("Copying files…", total_files)
            ok, err = self._copy_worker(total_files)
            if not ok:
                # remove the partial copy; the original is untouched
                shutil.rmtree(self.out, ignore_errors=True)
                self.failed.emit(
                    "Copying failed (nothing was modified)",
                    err + "\n\nThe partial output folder was deleted.",
                )
                return
            self.log.emit("ok", f"Copied {total_files} file(s) to {self.out}.")

            # Anonymize the COPY only — master_root is now the output folder.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                folders = anon.discover_patient_folders(self.out)
            for line in buf.getvalue().splitlines():
                self.log.emit("warn", line)
            if not folders:
                self.log.emit("warn", "No patient folders found in the copy.")
                self.box.emit("warning", "No patients",
                              f"No patient folders found under:\n\n{self.out}")
                self.phase.emit("Idle", 0)
                return

            total = sum(len(anon.collect_dicom_files(f)) for f in folders)
            n_pat = len(folders)
            self.log.emit("info",
                          f"Patients found: {n_pat}, DICOM files: {total}. "
                          "Tag overwrite ID: subject_id from patient folder.")
            self.phase.emit(f"Anonymizing… ({total} DICOM files)", total)

            all_rows: list[dict] = []
            results: list[tuple[str, bool, str | None]] = []
            state = {"done": 0}

            for idx, pf in enumerate(folders):
                name = pf.name
                self.progress.emit(state["done"], total, idx, n_pat, name)
                adapter = ProgressAdapter(
                    lambda n=1: self._bump(state, total, idx, n_pat, name, n)
                )
                try:
                    rows, ok_flag, err = anon.process_patient(
                        self.out, pf, adapter
                    )
                except Exception as exc:  # keep going with the next patient
                    rows, ok_flag, err = [], False, str(exc)
                    self.log.emit("err", traceback.format_exc())
                all_rows.extend(rows)
                results.append((name, ok_flag, err))
                self.result.emit(name, anon.subject_id_from_folder(name),
                                 len(rows), ok_flag, err or "")

            # CSV: same columns as anon.main(), minus anonym_id.
            df = pd.DataFrame(all_rows)
            existing = [c for c in COLUMN_ORDER if c in df.columns]
            extra = [c for c in df.columns if c not in existing and c != "anonym_id"]
            df = df[existing + extra]
            saved_to = self.csv_path
            try:
                df.to_csv(self.csv_path, index=False)
            except Exception as exc:
                saved_to = Path.home() / f"{self.out.name}_log_backup.csv"
                df.to_csv(saved_to, index=False)
                self.log.emit("err",
                              f"Could not write {self.csv_path}: {exc}\n"
                              f"Saved a fallback copy to {saved_to} instead.")

            successful = sum(1 for _, ok_flag, _ in results if ok_flag)
            failed = len(results) - successful
            self.finished_ok.emit(successful, failed, len(results), len(df),
                                  str(saved_to))
        except Exception:
            self.failed.emit("Anonymization failed", traceback.format_exc())

    @staticmethod
    def _bump(state: dict, total: int, idx: int, n_pat: int, name: str, n: int = 1) -> None:
        state["done"] += n
        # progress is delivered through a dedicated signal via a shim worker
        PROGRESS_BRIDGE.emit_progress(state["done"], total, idx, n_pat, name)


class _ProgressBridge:
    """process_patient calls the adapter from inside the worker thread; this
    bridge forwards those calls onto the worker's signal safely."""

    def __init__(self) -> None:
        self._worker: AnonymizeWorker | None = None

    def attach(self, worker: AnonymizeWorker) -> None:
        self._worker = worker

    def emit_progress(self, done: int, total: int, idx: int, n_pat: int, name: str) -> None:
        if self._worker is not None:
            self._worker.progress.emit(done, total, idx, n_pat, name)


PROGRESS_BRIDGE = _ProgressBridge()


# ----------------------------------------------------------------------------
# Styled building blocks
# ----------------------------------------------------------------------------
def make_button(text: str, kind: str = "outline", tip: str = "") -> QPushButton:
    btn = QPushButton(text)
    btn.setProperty("kind", kind)
    btn.setCursor(Qt.PointingHandCursor)
    if tip:
        btn.setToolTip(tip)
    return btn


class StatCard(QFrame):
    def __init__(self, caption: str, colour: str):
        super().__init__()
        self.setObjectName("statCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(0)
        self.value = QLabel("–")
        self.value.setObjectName("statValue")
        self.value.setStyleSheet(f"color: {colour};")
        self.value.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        cap = QLabel(caption)
        cap.setStyleSheet(f"color: {MUTED}; font-size: 8pt; font-weight: bold;")
        lay.addWidget(self.value)
        lay.addWidget(cap)
        self.setStyleSheet(
            """
            #statCard {
                background: #121b2b;
                border: 1px solid #1e2a3d;
                border-top: 3px solid %s;
                border-radius: 4px;
            }
            """ % colour
        )

    def set(self, text: str) -> None:
        self.value.setText(text)


# ----------------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------------
class App(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("NullPulse by MiitHertz")
        self.resize(1100, 720)
        self.setMinimumSize(900, 600)

        self.busy = False
        self._auto_output = ""
        self.scan_worker: ScanWorker | None = None
        self.anon_worker: AnonymizeWorker | None = None

        self._build_ui()
        self._log("info", "Ready. Choose a master folder to begin. "
                          "The original folder is never modified — anonymization "
                          "runs on a copy.")

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # ---------- header ----------
        header = QFrame()
        header.setObjectName("header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(20, 10, 20, 8)
        icon = QLabel("◈")
        icon.setStyleSheet(f"color: {PRIMARY}; font-size: 20pt;")
        title = QLabel("NULLPULSE")
        title.setStyleSheet(f"color: {TEXT}; font-size: 18pt; font-weight: bold; letter-spacing: 2px;")
        byline = QLabel("by MiitHertz")
        byline.setStyleSheet(f"color: {ACCENT}; font-size: 9pt; font-weight: bold;")
        subtitle = QLabel("Anonymize MRI patient folders and keep an audit log — "
                          "your originals are never modified")
        subtitle.setStyleSheet(f"color: {MUTED}; font-size: 9pt;")
        badge = QLabel("LOCAL · OFFLINE")
        badge.setStyleSheet(
            f"color: {ACCENT}; border: 1px solid {ACCENT_DEEP}; "
            "border-radius: 4px; padding: 3px 10px; font-size: 9pt; font-weight: bold;"
        )
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        title_col.addWidget(title)
        title_col.addWidget(byline)
        title_col.addWidget(subtitle)
        hl.addWidget(icon)
        hl.addSpacing(10)
        hl.addLayout(title_col)
        hl.addStretch()
        hl.addWidget(badge, alignment=Qt.AlignVCenter)
        root_lay.addWidget(header)

        # ---------- body ----------
        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(18, 10, 18, 6)
        body_lay.setSpacing(10)
        root_lay.addWidget(body, 1)

        # folders card
        card = QFrame()
        card.setObjectName("card")
        cl = QGridLayout(card)
        cl.setContentsMargins(14, 8, 14, 8)
        cl.setHorizontalSpacing(10)
        cl.setVerticalSpacing(4)
        section = QLabel("01 · SELECT FOLDERS")
        section.setStyleSheet(f"color: {ACCENT}; font-size: 9pt; font-weight: bold;")
        cl.addWidget(section, 0, 0, 1, 2)

        lbl1 = QLabel("Master root folder")
        self.ent_root = QLabel("")
        self.ent_root.setObjectName("pathField")
        btn_browse = make_button("Browse…", "small", "Pick the master folder")
        btn_browse.clicked.connect(self._browse)
        self.btn_browse = btn_browse
        cl.addWidget(lbl1, 1, 0)
        cl.addWidget(self.ent_root, 1, 1)
        cl.addWidget(btn_browse, 1, 2)

        lbl2 = QLabel("Output folder")
        self.ent_output = QLabel("")
        self.ent_output.setObjectName("pathField")
        btn_browse_out = make_button("Browse…", "small",
                                     "Where the anonymized copy goes")
        btn_browse_out.clicked.connect(self._browse_output)
        self.btn_browse_out = btn_browse_out
        cl.addWidget(lbl2, 2, 0)
        cl.addWidget(self.ent_output, 2, 1)
        cl.addWidget(btn_browse_out, 2, 2)

        note = QLabel("The CSV audit log is saved inside the output folder as "
                      "anonymization_log.csv.")
        note.setStyleSheet(f"color: {MUTED}; font-size: 8pt; font-style: italic;")
        cl.addWidget(note, 3, 1, Qt.AlignLeft)
        cl.setColumnStretch(1, 1)

        # keep a QLineEdit-like editable state: use QLabel + browse only,
        # values tracked in plain strings
        self._root_text = ""
        self._output_text = ""

        body_lay.addWidget(card)

        # actions
        actions = QHBoxLayout()
        self.btn_scan = make_button("02  Scan / Preview", "outline",
                                    "Read-only preview. Nothing is changed.")
        self.btn_scan.clicked.connect(self._on_scan)
        self.btn_anon = make_button("03  Anonymize", "primary",
                                    "Copies the master folder to the output "
                                    "folder, then anonymizes the copy.")
        self.btn_anon.clicked.connect(self._on_anonymize)
        self.btn_open_folder = make_button("Open folder", "link",
                                           "Open the anonymized output folder.")
        self.btn_open_folder.clicked.connect(self._open_folder)
        self.btn_open_csv = make_button("Open CSV", "link",
                                        "Open the CSV audit log.")
        self.btn_open_csv.clicked.connect(self._open_csv)
        actions.addWidget(self.btn_scan)
        actions.addWidget(self.btn_anon)
        actions.addSpacing(10)
        actions.addStretch()
        actions.addWidget(self.btn_open_folder)
        actions.addWidget(self.btn_open_csv)
        body_lay.addLayout(actions)

        # stats
        stats = QHBoxLayout()
        stats.setSpacing(8)
        self.st_patients = StatCard("PATIENTS", ACCENT)
        self.st_files = StatCard("DICOM FILES", PURPLE)
        self.st_ok = StatCard("SUCCESSFUL", OK)
        self.st_fail = StatCard("FAILED", ERR)
        for w in (self.st_patients, self.st_files, self.st_ok, self.st_fail):
            stats.addWidget(w, 1)
        body_lay.addLayout(stats)

        # progress
        prog = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        self.var_progress = QLabel("Idle")
        self.var_progress.setStyleSheet(f"color: {MUTED}; font-size: 9pt;")
        prog.addWidget(self.progress, 1)
        prog.addWidget(self.var_progress)
        body_lay.addLayout(prog)

        # tabs
        self.nb = QTabWidget()
        self.nb.setDocumentMode(True)

        # --- Scan / Preview tab ---
        self.tree_scan = self._make_table(
            ["FOLDER", "SUBJECT ID", "LAYOUT", "IMAGING SETS", "DICOM FILES"],
            [230, 130, 110, 290, 100],
            [True, False, False, True, False],
            ["left", "left", "left", "left", "right"],
            "Choose a folder and click Scan to preview patients",
        )
        self.nb.addTab(self.tree_scan, "  Scan / Preview  ")

        # --- Results tab ---
        self.tree_res = self._make_table(
            ["FOLDER", "SUBJECT ID", "FILES", "STATUS", "ERROR"],
            [220, 120, 80, 130, 360],
            [True, False, False, False, True],
            ["left", "left", "right", "left", "left"],
            "Results appear here after you click Anonymize",
        )
        self.nb.addTab(self.tree_res, "  Anonymize results  ")

        # --- Log tab ---
        logw = QWidget()
        ll = QVBoxLayout(logw)
        ll.setContentsMargins(4, 6, 4, 6)
        tools = QHBoxLayout()
        tools.addStretch()
        btn_copy = make_button("Copy log", "small")
        btn_copy.clicked.connect(self._copy_log)
        btn_clear = make_button("Clear log", "small")
        btn_clear.clicked.connect(self._clear_log)
        tools.addWidget(btn_copy)
        tools.addWidget(btn_clear)
        ll.addLayout(tools)
        self.txt = QTextEdit()
        self.txt.setReadOnly(True)
        self.txt.setFont(QFont("Consolas", 9))
        self.txt.setStyleSheet(
            f"background: {BG_ALT}; color: {TEXT}; border: 1px solid {BORDER};"
            f"selection-background-color: {SEL}; padding: 6px;"
        )
        self.txt.setPlaceholderText("Log output appears here…")
        ll.addWidget(self.txt, 1)
        self.nb.addTab(logw, "  Log  ")

        body_lay.addWidget(self.nb, 1)

        # ---------- status bar ----------
        sb = QFrame()
        sb.setObjectName("statusbar")
        sl = QHBoxLayout(sb)
        sl.setContentsMargins(20, 5, 20, 5)
        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color: {FAINT}; font-size: 9pt;")
        self.var_status = QLabel("Ready")
        self.var_status.setStyleSheet(f"color: {MUTED}; font-size: 9pt; font-weight: bold;")
        self.var_path = QLabel("")
        self.var_path.setStyleSheet(f"color: {FAINT}; font-size: 9pt; font-family: Consolas;")
        sl.addWidget(self.status_dot)
        sl.addWidget(self.var_status)
        sl.addStretch()
        sl.addWidget(self.var_path)
        root_lay.addWidget(sb)

        self._lockable = [self.btn_browse, self.btn_browse_out,
                          self.btn_scan, self.btn_anon]

    def _make_table(self, headers, widths, stretches, aligns, empty_text):
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setSelectionBehavior(QTableWidget.SelectRows)
        t.setShowGrid(False)
        t.setAlternatingRowColors(True)
        t.setStyleSheet(
            f"""
            QTableWidget {{
                background: {BG_ALT};
                alternate-background-color: {ROW_ODD};
                color: {TEXT};
                border: 1px solid {BORDER};
                gridline-color: {BORDER};
                font-size: 10pt;
            }}
            QTableWidget::item {{ padding: 4px 8px; }}
            QTableWidget::item:selected {{ background: {SEL}; color: {TEXT}; }}
            QHeaderView::section {{
                background: {BG_ALT};
                color: {MUTED};
                font-weight: bold;
                font-size: 9pt;
                padding: 5px 8px;
                border: none;
                border-bottom: 1px solid {BORDER};
            }}
            """
        )
        for i, (w, st) in enumerate(zip(widths, stretches)):
            t.setColumnWidth(i, w)
            header = t.horizontalHeader()
            header.setSectionResizeMode(
                i, QHeaderView.Stretch if st else QHeaderView.Interactive
            )
        # empty-state overlay label
        t._empty = QLabel(empty_text)
        t._empty.setStyleSheet(f"background: transparent; color: {FAINT}; font-size: 11pt;")
        t._empty.setAlignment(Qt.AlignCenter)
        t._empty.setAttribute(Qt.WA_TransparentForMouseEvents)
        return t

    def _set_empty(self, t: QTableWidget, empty: bool) -> None:
        if empty:
            t._empty.setGeometry(t.viewport().rect())
            t._empty.setParent(t.viewport())
            t._empty.show()
        else:
            t._empty.hide()

    def _add_row(self, t: QTableWidget, values, colour: str | None = None) -> None:
        r = t.rowCount()
        t.insertRow(r)
        for c, v in enumerate(values):
            item = QTableWidgetItem(str(v))
            if c == 4 and t is self.tree_scan:   # DICOM FILES column
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if c == 2 and t is self.tree_res:    # FILES column
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if colour:
                item.setForeground(QColor(colour))
            item.setBackground(QColor(ROW_EVEN if r % 2 == 0 else ROW_ODD))
            t.setItem(r, c, item)
        t._empty.hide()
        t.scrollToBottom()

    # --------------------------------------------------------------- helpers
    def _log(self, level: str, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        colour = {"info": TEXT, "ok": OK, "err": ERR, "warn": WARN}.get(level, TEXT)
        self.txt.append(f'<span style="color:{FAINT}">[{ts}]</span> '
                        f'<span style="color:{colour}">{text}</span>')
        self.txt.verticalScrollBar().setValue(self.txt.verticalScrollBar().maximum())

    def _clear_log(self) -> None:
        self.txt.clear()

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.txt.toPlainText())
        self.var_status.setText("Log copied to clipboard")

    def _set_dot(self, colour: str) -> None:
        self.status_dot.setStyleSheet(f"color: {colour}; font-size: 9pt;")

    def _set_busy(self, busy: bool, status: str | None = None) -> None:
        self.busy = busy
        for w in self._lockable:
            w.setEnabled(not busy)
        self.var_status.setText(status or ("Working…" if busy else "Ready"))
        if busy:
            self._set_dot(ACCENT)
        elif status and ("complete" in status or "Done" in status):
            self._set_dot(OK)
        else:
            self._set_dot(FAINT)

    def _reset_progress(self, text: str = "Idle") -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.var_progress.setText(text)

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

    def _display_paths(self) -> None:
        self.ent_root.setText(self._root_text)
        self.ent_output.setText(self._output_text)

    def _get_root(self) -> Path | None:
        text = self._root_text.strip()
        if not text:
            QMessageBox.warning(self, "No folder",
                                "Please choose the master root folder first.")
            return None
        root = Path(text)
        if not root.is_dir():
            QMessageBox.critical(self, "Folder not found",
                                 f"This folder does not exist:\n\n{root}")
            return None
        return root.resolve()

    def _warn_wrong_level(self, root: Path) -> bool:
        """True if the user was warned about a patient-level folder and cancelled."""
        if anon.SUBJECT_ID_RE.search(root.name):
            btn = QMessageBox.question(
                self, "Check the selected folder",
                f'"{root.name}" looks like a single patient folder, not the master '
                "root folder.\n\nChoose its parent folder instead.\n\n"
                "Continue anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if btn != QMessageBox.Yes:
                self._log("warn", f"Cancelled: {root.name} looks like a patient folder.")
                return True
            self._log("warn", f"Continuing anyway: {root.name} looks like a patient folder.")
        return False

    def _get_output(self, root: Path) -> Path | None:
        text = self._output_text.strip()
        if not text:
            text = self._default_output(root)
            self._output_text = text
            self._display_paths()
        out = Path(text).resolve()

        if out == root or root in out.parents or out in root.parents \
                or out == root.parent or (out.parent == root.parent and out.name == root.name):
            QMessageBox.critical(
                self, "Invalid output folder",
                "The output folder must be a different folder, outside the "
                "master folder.\n\nChoose a location outside it, so the copy is "
                "not mixed with the originals.",
            )
            return None
        if out.exists() and any(out.iterdir()):
            QMessageBox.critical(
                self, "Output folder not empty",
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
        box = QMessageBox(self)
        box.setWindowTitle("CSV already exists")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"This audit log already exists:\n\n{csv_path}\n\n"
                    "Yes = save as a new file with a timestamp\n"
                    "No = overwrite it\nCancel = abort")
        yes = box.addButton("Save as new", QMessageBox.YesRole)
        over = box.addButton("Overwrite", QMessageBox.NoRole)
        box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        box.exec()
        clicked = box.clickedButton()
        if clicked is over:
            return csv_path
        if clicked is yes:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            return csv_path.with_name(f"{csv_path.stem}_{stamp}{csv_path.suffix}")
        return None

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

    # --------------------------------------------------------- file pickers
    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "Select master root folder",
            self._root_text or str(Path.home()),
        )
        if not d:
            return
        d = os.path.normpath(d)
        self._root_text = d
        if not self._output_text.strip() or self._output_text == self._auto_output:
            self._auto_output = self._default_output(Path(d))
            self._output_text = self._auto_output
        self._display_paths()
        self.var_path.setText(d)
        self._log("info", f"Selected folder: {d}")

    def _browse_output(self) -> None:
        d = QFileDialog.getExistingDirectory(
            self, "Select output folder (will be created if needed)",
            self._output_text or self._root_text or str(Path.home()),
        )
        if not d:
            return
        self._output_text = os.path.normpath(d)
        self._display_paths()

    def _open_folder(self) -> None:
        text = self._output_text.strip()
        if text and Path(text).is_dir():
            open_in_os(Path(text))
        else:
            QMessageBox.information(
                self, "No output yet",
                "The output folder does not exist yet. Run Anonymize first.")

    def _open_csv(self) -> None:
        out_text = self._output_text.strip()
        if out_text:
            csv_candidate = Path(self._default_csv(Path(out_text)))
            if csv_candidate.is_file():
                open_in_os(csv_candidate)
                return
        QMessageBox.information(
            self, "No CSV yet", "The CSV log does not exist yet. Run Anonymize first.")

    # -------------------------------------------------------------- actions
    def _on_scan(self) -> None:
        root = self._get_root()
        if not root:
            return
        if self._warn_wrong_level(root):
            return
        self.tree_scan.setRowCount(0)
        self._set_empty(self.tree_scan, True)
        for card in (self.st_patients, self.st_files, self.st_ok, self.st_fail):
            card.set("–")
        self.nb.setCurrentIndex(0)
        self.var_path.setText(str(root))
        self._log("info", f"Scanning {root}")
        self._set_busy(True, "Scanning…")
        self.progress.setRange(0, 0)   # indeterminate
        self.var_progress.setText("Scanning…")
        self.scan_worker = ScanWorker(root)
        self.scan_worker.done.connect(self._on_scan_done)
        self.scan_worker.failed.connect(self._on_failed)
        self.scan_worker.log.connect(self._log)
        self.scan_worker.finished.connect(lambda: None)
        self.scan_worker.start()

    def _on_scan_done(self, rows, total, skipped) -> None:
        self._reset_progress("Idle")
        for r in rows:
            self._add_row(self.tree_scan, r)
        self.st_patients.set(str(len(rows)))
        self.st_files.set(str(total))
        self._log("ok", f"Scan complete: {len(rows)} patient folder(s), {total} DICOM file(s).")
        if skipped:
            self._log("warn", f"{skipped} hashed root folder(s) skipped.")
        self._set_busy(False, f"Scan complete · {len(rows)} patient(s), {total} file(s)"
                       + (f" · {skipped} hashed folder(s) skipped" if skipped else ""))
        self._set_dot(OK)
        if not rows:
            self._set_empty(self.tree_scan, True)
            QMessageBox.warning(self, "No patients",
                                "No patient folders were found in this folder.")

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
        csv_path = self._resolve_csv_conflict(csv_path)
        if csv_path is None:
            self._log("warn", "Anonymization cancelled before copying (CSV conflict).")
            return
        space_error = self._check_disk_space(root, out)
        if space_error:
            QMessageBox.critical(self, "Not enough disk space", space_error)
            self._log("err", space_error.replace("\n\n", " "))
            return

        btn = QMessageBox.question(
            self, "Confirm anonymization",
            "Your original folder will NOT be modified.\n\n"
            f"Anonymized copies will be written to:\n{out}\n\n"
            "The CSV audit log (with the original patient identifiers) will be "
            f"saved to:\n{csv_path}\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if btn != QMessageBox.Yes:
            return

        self.tree_res.setRowCount(0)
        self._set_empty(self.tree_res, True)
        self.st_ok.set("0")
        self.st_fail.set("0")
        self.nb.setCurrentIndex(1)
        self.var_path.setText(str(out))
        self._log("info", f"Anonymizing copy of {root}")
        self._log("info", f"Output folder: {out}")
        self._log("info", f"CSV audit log: {csv_path}")
        self._set_busy(True, "Copying files…")
        self._set_dot(ACCENT)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.var_progress.setText("Preparing copy…")

        self.anon_worker = AnonymizeWorker(root, out, csv_path)
        PROGRESS_BRIDGE.attach(self.anon_worker)
        self.anon_worker.phase.connect(self._on_phase)
        self.anon_worker.copy_progress.connect(self._on_copy_progress)
        self.anon_worker.progress.connect(self._on_progress)
        self.anon_worker.log.connect(self._log)
        self.anon_worker.result.connect(self._on_result)
        self.anon_worker.finished_ok.connect(self._on_done)
        self.anon_worker.failed.connect(self._on_failed)
        self.anon_worker.box.connect(
            lambda lvl, title, text: (
                QMessageBox.warning(self, title, text) if lvl == "warning"
                else QMessageBox.critical(self, title, text)
            )
        )
        self.anon_worker.start()

    # ------------------------------------------------------- worker callbacks
    def _on_phase(self, label: str, total: int) -> None:
        self.var_progress.setText(label)
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(0)

    def _on_copy_progress(self, copied: int, total: int) -> None:
        if total:
            self.progress.setRange(0, total)
            self.progress.setValue(copied)
        self.var_progress.setText(f"Copying files… {copied}/{total}")

    def _on_progress(self, done: int, total: int, idx: int, n_pat: int, name: str) -> None:
        pct = int(done * 100 / total) if total else 100
        self.progress.setRange(0, total or 1)
        self.progress.setValue(done)
        self.var_progress.setText(f"{pct}%  ·  {name}  ({idx + 1}/{n_pat})")

    def _on_result(self, folder: str, subject: str, files: int, ok: bool, err: str) -> None:
        status = "✔ Successful" if ok else "✖ Fail"
        self._add_row(self.tree_res, (folder, subject, files, status, err),
                      colour=OK if ok else ERR)
        self._log("ok" if ok else "err",
                  f"{folder} → {subject}: {status}" + (f" — {err}" if err else ""))
        ok_count = sum(
            1 for r in range(self.tree_res.rowCount())
            if self.tree_res.item(r, 3).text().startswith("✔")
        )
        total_rows = self.tree_res.rowCount()
        self.st_ok.set(str(ok_count))
        self.st_fail.set(str(total_rows - ok_count))

    def _on_done(self, successful: int, failed: int, n: int, total_rows: int,
                 csv_path: str) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.var_progress.setText("100%  ·  done")
        self.st_patients.set(str(n))
        self.st_files.set(str(total_rows))
        self.st_ok.set(str(successful))
        self.st_fail.set(str(failed))
        summary = f"Summary: {successful} Successful, {failed} Fail (of {n} patients)"
        self._log("ok" if not failed else "warn", summary)
        self._log("info", f"Total DICOM rows: {total_rows}")
        self._log("info", f"Audit log saved to: {csv_path}")
        self._set_busy(False, "Done · " + summary.replace("Summary: ", ""))
        self._set_dot(OK if not failed else ERR)
        QMessageBox.information(
            self, "Anonymization finished",
            f"{summary}\n\nTotal DICOM rows: {total_rows}\n\nAudit log:\n{csv_path}",
        )

    def _on_failed(self, title: str, tb: str) -> None:
        self._log("err", f"{title}\n{tb}")
        self._reset_progress("Idle")
        self._set_busy(False, title)
        self._set_dot(ERR)
        self.nb.setCurrentIndex(2)
        last = tb.strip().splitlines()[-1] if tb.strip() else ""
        QMessageBox.critical(self, title, f"{last}\n\nSee the Log tab for details.")

    # ---------------------------------------------------------------- close
    def closeEvent(self, event) -> None:
        if self.busy:
            btn = QMessageBox.question(
                self, "Job running", "A job is still running. Quit anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if btn != QMessageBox.Yes:
                event.ignore()
                return
        event.accept()


def load_dark_palette(app: QApplication) -> None:
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(BG))
    palette.setColor(QPalette.WindowText, QColor(TEXT))
    palette.setColor(QPalette.Base, QColor(BG_ALT))
    palette.setColor(QPalette.AlternateBase, QColor(ROW_ODD))
    palette.setColor(QPalette.Text, QColor(TEXT))
    palette.setColor(QPalette.Button, QColor(CARD))
    palette.setColor(QPalette.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.Highlight, QColor(SEL))
    palette.setColor(QPalette.HighlightedText, QColor(TEXT))
    palette.setColor(QPalette.ToolTipBase, QColor("#111827"))
    palette.setColor(QPalette.ToolTipText, QColor(TEXT))
    palette.setColor(QPalette.PlaceholderText, QColor(FAINT))
    app.setPalette(palette)

    app.setStyleSheet(
        f"""
        QWidget {{ background: {BG}; color: {TEXT}; font-family: 'Segoe UI'; }}
        QLabel {{ background: transparent; }}
        QFrame#header, QFrame#statusbar {{ background: {BG_ALT}; }}
        QFrame#card {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 4px; }}
        QLabel#pathField {{
            background: {FIELD};
            border: 1px solid {BORDER};
            border-radius: 3px;
            padding: 5px 8px;
            font-family: Consolas;
            font-size: 9pt;
        }}
        QPushButton {{
            border: 1px solid {ACCENT_DEEP};
            background: {CARD};
            color: {ACCENT};
            padding: 7px 14px;
            font-weight: bold;
            font-size: 10pt;
            border-radius: 3px;
        }}
        QPushButton:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT}; }}
        QPushButton:disabled {{ color: {FAINT}; border-color: {BORDER}; }}
        QPushButton[kind="primary"] {{
            background: {PRIMARY}; color: white; border-color: {PRIMARY};
        }}
        QPushButton[kind="primary"]:hover {{ background: {PRIMARY_HOVER}; }}
        QPushButton[kind="primary"]:disabled {{ background: #17304f; color: #4a6a8f; }}
        QPushButton[kind="small"] {{ padding: 5px 12px; font-size: 9pt; }}
        QPushButton[kind="link"] {{
            border: none; background: transparent; color: {MUTED};
        }}
        QPushButton[kind="link"]:hover {{ color: {TEXT}; background: {CARD}; }}
        QProgressBar {{
            background: {FIELD};
            border: none;
            border-radius: 4px;
        }}
        QProgressBar::chunk {{ background: {ACCENT}; border-radius: 4px; }}
        QTabWidget::pane {{ border: none; top: 0px; }}
        QTabBar::tab {{
            background: {BG}; color: {MUTED};
            padding: 6px 16px; font-weight: bold; font-size: 10pt;
            border: none;
        }}
        QTabBar::tab:selected {{ color: {ACCENT}; }}
        QTabBar::tab:hover {{ color: {TEXT}; }}
        QScrollBar:vertical {{
            background: {BG_ALT}; width: 10px; border: none;
        }}
        QScrollBar::handle:vertical {{
            background: {CARD}; min-height: 30px; border-radius: 5px;
        }}
        QScrollBar::handle:vertical:hover {{ background: {ACCENT_DEEP}; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
        QScrollBar:horizontal {{ background: {BG_ALT}; height: 10px; border: none; }}
        QScrollBar::handle:horizontal {{
            background: {CARD}; min-width: 30px; border-radius: 5px;
        }}
        """
    )


def main() -> int:
    app = QApplication(sys.argv)
    load_dark_palette(app)
    win = App()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
