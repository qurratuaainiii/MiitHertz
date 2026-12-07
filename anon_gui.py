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
import html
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
import pydicom
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QDialog,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QStackedWidget,
    QScrollArea,
    QSizePolicy,
    QLineEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anon  # noqa: E402  (the unchanged logic module)

# ----------------------------------------------------------------------------
# Palette — flat clinical workspace
# ----------------------------------------------------------------------------
BG = "#ffffff"
BG_ALT = "#f5f7f9"
CARD = "#ffffff"
BORDER = "#dce4e8"
FIELD = "#ffffff"
ROW_EVEN = "#ffffff"
ROW_ODD = "#f6f8fa"
SEL = "#dcefeb"
TEXT = "#172b3a"
MUTED = "#526578"
FAINT = "#64748b"
ACCENT = "#0f766e"
ACCENT_DEEP = "#115e59"
ACCENT_HOVER = "#eaf5f2"
HEADER_BG = "#eef7f5"
PRIMARY = ACCENT
PRIMARY_HOVER = ACCENT_DEEP
PURPLE = TEXT
OK = "#16734f"
ERR = "#a12832"
WARN = "#93600a"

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
# Worker threads (all logic calls into anon.py, unchanged)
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
                self.failed.emit("No patients", f"No patient folders found under: {self.out}")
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
    btn.setFixedHeight(40 if kind != "small" else 34)
    btn.setMinimumWidth(116 if kind != "small" else 88)
    btn.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
    if tip:
        btn.setToolTip(tip)
    return btn


class StatCard(QWidget):
    """Unboxed metric: typography instead of a dashboard card."""
    def __init__(self, caption: str, colour: str):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        self.value = QLabel("–")
        self.value.setStyleSheet(f"color: {colour}; font-size: 21pt; font-weight: 600;")
        cap = QLabel(caption)
        cap.setStyleSheet(f"color: {MUTED}; font-size: 10pt;")
        lay.addWidget(self.value)
        lay.addWidget(cap)

    def set(self, text: str) -> None:
        self.value.setText(text)


# ----------------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------------
class App(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("NullPulse by MiitHertz")
        # Use logical pixels and fit the actual available desktop (including Windows DPI scaling).
        self.setMinimumSize(680, 460)
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen else None
        self.resize(min(1000, max(680, area.width() - 40)) if area else 960,
                    min(670, max(460, area.height() - 64)) if area else 620)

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
        self._root_text = ""
        self._output_text = ""
        self._actual_csv = None
        self._review_ready = False
        self._completed = False
        self._return_page = 3
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(28, 12, 28, 10)
        root.setSpacing(8)

        def label(text, size=10, color=TEXT, bold=False):
            w = QLabel(text)
            w.setTextFormat(Qt.PlainText)
            w.setWordWrap(False)
            w.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
            w.setStyleSheet(f"color: {color}; font-size: {size}pt; font-weight: {600 if bold else 400};")
            return w

        def line():
            w = QFrame()
            w.setFrameShape(QFrame.HLine)
            w.setFixedHeight(1)
            w.setStyleSheet(f"background: {BORDER}; border: none;")
            return w

        def page():
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.setContentsMargins(0, 8, 0, 4)
            lay.setSpacing(8)
            lay.setSizeConstraint(QLayout.SetMinimumSize)
            return w, lay

        def add_page(w):
            # The scroll area is a fallback for small laptop screens; content
            # can never be squeezed below its natural minimum height.
            sc = QScrollArea()
            sc.setWidgetResizable(True)
            sc.setFrameShape(QFrame.NoFrame)
            sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            sc.setWidget(w)
            self.nb.addWidget(sc)

        def heading(lay, title, subtitle):
            lay.addWidget(label(title, 19, TEXT, True))
            sub = label(subtitle, 10, MUTED)
            sub.setWordWrap(True)
            lay.addWidget(sub)

        def button(text, slot, kind="outline"):
            w = make_button(text, kind)
            w.clicked.connect(slot)
            return w

        # Shared header and three-step navigation (not clickable).
        hero = QFrame()
        hero.setObjectName("heroPanel")
        hero_lay = QHBoxLayout(hero)
        hero_lay.setContentsMargins(20, 10, 20, 10)
        hero_lay.setSpacing(12)
        brand = QVBoxLayout()
        brand.setSpacing(2)
        brand.addWidget(label("NullPulse", 19, TEXT, True))
        brand.addWidget(label("by MiitHertz  ·  DICOM Privacy Workspace", 10, MUTED))
        hero_lay.addLayout(brand, 1)
        hero_lay.addWidget(label("🔒  Local processing", 10, ACCENT, True), alignment=Qt.AlignVCenter)
        root.addWidget(hero)
        root.addWidget(line())
        steps = QHBoxLayout()
        steps.setSpacing(18)
        self.step_labels = []
        for i, text in enumerate(("01  Select data", "02  Review files", "03  Results")):
            if i:
                steps.addWidget(label("›", 14, FAINT))
            w = label(text, 11, MUTED, True)
            steps.addWidget(w)
            self.step_labels.append(w)
        steps.addStretch(1)
        root.addLayout(steps)
        root.addWidget(line())

        self.nb = QStackedWidget()
        root.addWidget(self.nb, 1)

        # Page 0 — review. Keep the full preview table from the original GUI.
        review, rl = page()
        heading(rl, "Review patient data", "Check the selected files before processing a copy.")
        self.review_note = label("Scanning the selected folder…", 10, MUTED)
        self.review_note.setWordWrap(True)
        rl.addWidget(self.review_note)
        stats = QHBoxLayout()
        self.st_patients = StatCard("Patient folders", TEXT)
        self.st_files = StatCard("DICOM files", TEXT)
        stats.addWidget(self.st_patients)
        stats.addWidget(self.st_files)
        stats.addStretch(2)
        rl.addLayout(stats)
        self.tree_scan = self._make_table(
            ["PATIENT FOLDER", "SUBJECT ID", "LAYOUT", "IMAGING SETS", "FILES"],
            [210, 115, 100, 230, 70], [True, False, False, True, False],
            ["left", "left", "left", "left", "right"], "No files to display")
        rl.addWidget(self.tree_scan, 1)
        limitation = label("Four DICOM metadata fields will be replaced. Other identifiers may remain.", 10, MUTED)
        limitation.setWordWrap(True)
        rl.addWidget(limitation)
        self.review_output = label("", 10, MUTED)
        self.review_output.setWordWrap(True)
        rl.addWidget(self.review_output)
        self.btn_back = button("Back", self._back_to_select, "link")
        self.btn_anon = button("Anonymize data", self._on_anonymize, "primary")
        # Review controls are placed in the fixed footer below.
        add_page(review)

        # Page 1 — processing and results, with only relevant actions visible.
        result, pl = page()
        self.result_title = label("Processing patient data", 22, TEXT, True)
        self.result_subtitle = label("Keep NullPulse open until processing finishes.", 10, MUTED)
        self.result_subtitle.setWordWrap(True)
        pl.addWidget(self.result_title)
        pl.addWidget(self.result_subtitle)
        metrics = QHBoxLayout()
        self.st_ok = StatCard("Patients successful", OK)
        self.st_fail = StatCard("Patients with errors", TEXT)
        metrics.addWidget(self.st_ok)
        metrics.addWidget(self.st_fail)
        self.st_processed_files = StatCard("Files in successful folders", TEXT)
        metrics.addWidget(self.st_processed_files)
        metrics.addStretch(1)
        pl.addLayout(metrics)
        self.tree_res = self._make_table(
            ["PATIENT FOLDER", "SUBJECT ID", "FILES", "STATUS", "DETAILS"],
            [200, 110, 70, 125, 260], [True, False, False, False, True],
            ["left", "left", "right", "left", "left"], "Results will appear as processing progresses")
        pl.addWidget(self.tree_res, 1)
        self.changed_note = label("", 10, TEXT)
        self.changed_note.setWordWrap(True)
        pl.addWidget(self.changed_note)
        self.result_warning = label("", 10, MUTED)
        self.result_warning.setWordWrap(True)
        pl.addWidget(self.result_warning)
        self.result_destination = label("", 10, MUTED)
        self.result_destination.setWordWrap(True)
        pl.addWidget(self.result_destination)
        self.btn_new = button("Start new session", self._new_session, "link")
        self.btn_open_csv = button("Verify changes", self._verify_changes)
        self.btn_open_folder = button("Open processed files", self._open_folder, "primary")
        # Results controls are placed in the fixed footer below.
        add_page(result)

        # Page 2 — technical details, out of the normal workflow.
        logs, ll = page()
        heading(ll, "Technical details", "Diagnostic information for troubleshooting. Logs may contain sensitive paths.")
        tools = QHBoxLayout()
        tools.addWidget(button("Back", self._return_from_logs, "link"))
        tools.addStretch()
        self.btn_copy_log = button("Copy log", self._copy_log, "small")
        tools.addWidget(self.btn_copy_log)
        tools.addWidget(button("Clear log", self._clear_log, "small"))
        ll.addLayout(tools)
        self.txt = QTextEdit()
        self.txt.setReadOnly(True)
        self.txt.setFont(QFont("Consolas", 10))
        self.txt.setPlaceholderText("Technical messages appear here.")
        ll.addWidget(self.txt, 1)
        add_page(logs)

        # Page 3 — landing / folder selection. No dashboard cards.
        select, sl = page()
        heading(sl, "Prepare patient data", "Choose the folder containing your MRI patient folders.")
        sl.addWidget(label("Patient data folder", 11, TEXT, True))
        row = QHBoxLayout()
        self.ent_root = QLineEdit()
        self.ent_root.setReadOnly(True)
        self.ent_root.setFixedHeight(40)
        self.ent_root.setMinimumWidth(0)
        self.ent_root.setPlaceholderText("No folder selected")
        self.btn_browse = button("Browse folder…", self._browse, "primary")
        row.addWidget(self.ent_root, 1)
        row.addWidget(self.btn_browse)
        sl.addLayout(row)
        folder_hint = label("Select the parent folder, not an individual patient's folder.", 10, MUTED)
        folder_hint.setWordWrap(True)
        sl.addWidget(folder_hint)
        sl.addSpacing(2)
        sl.addWidget(label("Output destination", 11, TEXT, True))
        row = QHBoxLayout()
        self.ent_output = QLineEdit()
        self.ent_output.setReadOnly(True)
        self.ent_output.setFixedHeight(40)
        self.ent_output.setMinimumWidth(0)
        self.ent_output.setPlaceholderText("Automatically assigned after folder selection")
        self.btn_browse_out = button("Change location", self._browse_output)
        self.btn_browse_out.setFixedWidth(156)
        self.btn_browse.setFixedWidth(156)
        row.addWidget(self.ent_output, 1)
        row.addWidget(self.btn_browse_out)
        sl.addLayout(row)
        sl.addWidget(label("A separate copy will be created at this location.", 10, MUTED))
        sl.addSpacing(2)
        sl.addWidget(line())
        original_note = label("✓  Original files are not modified by the desktop workflow.", 11, ACCENT, True)
        original_note.setWordWrap(True)
        sl.addWidget(original_note)
        privacy = label("Audit report contains original patient identifiers. Store it securely.", 10, MUTED)
        privacy.setWordWrap(True)
        sl.addWidget(privacy)
        sl.addStretch(1)
        add_page(select)

        # Keep the primary action outside the scroll area on the selection page.
        self.btn_scan = button("Review files  →", self._on_scan, "primary")
        self.btn_scan.setMinimumWidth(156)

        # Shared progress and quiet footer.
        self.progress_panel = QWidget()
        pr = QVBoxLayout(self.progress_panel)
        pr.setContentsMargins(0, 0, 0, 0)
        pr.setSpacing(4)
        self.var_progress = label("Idle", 10, MUTED)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)
        pr.addWidget(self.var_progress)
        pr.addWidget(self.progress)
        root.addWidget(self.progress_panel)
        root.addWidget(line())
        footer = QHBoxLayout()
        self.status_dot = label("●", 10, FAINT)
        self.var_status = label("Ready", 10, MUTED)
        self.var_status.setWordWrap(True)
        self.var_path = QLabel("")  # kept for existing callbacks; paths shown on relevant pages
        self.var_path.hide()
        self.btn_details = button("Technical details", self._show_logs, "link")
        self.btn_details.setFixedHeight(30)
        footer.addWidget(self.status_dot)
        footer.addWidget(self.var_status)
        footer.addWidget(self.btn_details)
        footer.addStretch(1)
        footer.addWidget(self.btn_back)
        footer.addWidget(self.btn_anon)
        footer.addWidget(self.btn_new)
        footer.addWidget(self.btn_open_csv)
        footer.addWidget(self.btn_open_folder)
        footer.addWidget(self.btn_scan)
        root.addLayout(footer)
        self._lockable = [self.btn_browse, self.btn_browse_out, self.btn_scan,
                          self.btn_anon, self.btn_back, self.btn_new, self.btn_details]
        self.nb.currentChanged.connect(self._refresh_ui)
        self.nb.setCurrentIndex(3)
        self._refresh_ui()

    def _refresh_ui(self, *_):
        index = self.nb.currentIndex()
        step = {3: 0, 0: 1, 1: 2, 2: {3: 0, 0: 1, 1: 2}.get(self._return_page, 0)}.get(index, 0)
        for i, w in enumerate(self.step_labels):
            w.setStyleSheet(f"color: {ACCENT if i == step else MUTED}; font-size: 11pt; font-weight: {700 if i == step else 400};")
        self.btn_scan.setVisible(index == 3)
        self.btn_scan.setEnabled(not self.busy and bool(self._root_text))
        browse_kind = "outline" if self._root_text else "primary"
        if self.btn_browse.property("kind") != browse_kind:
            self.btn_browse.setProperty("kind", browse_kind)
            self.btn_browse.style().unpolish(self.btn_browse)
            self.btn_browse.style().polish(self.btn_browse)
        self.btn_browse_out.setEnabled(not self.busy and bool(self._root_text))
        self.btn_back.setVisible(index == 0 and not self.busy)
        self.btn_anon.setVisible(index == 0 and not self.busy)
        self.btn_anon.setEnabled(not self.busy and self._review_ready)
        self.btn_new.setVisible(index == 1 and not self.busy)
        self.btn_open_folder.setVisible(index == 1 and not self.busy and self._completed)
        self.btn_open_csv.setVisible(index == 1 and not self.busy and self._completed and self._actual_csv is not None)
        self.btn_details.setVisible(index != 2 and not self.busy)
        self.status_dot.setVisible(self.busy)
        self.var_status.setVisible(self.busy)
        self.progress_panel.setVisible(self.busy)

    def _back_to_select(self):
        if not self.busy:
            self._review_ready = False
            self.nb.setCurrentIndex(3)

    def _show_logs(self):
        if not self.busy:
            self.btn_copy_log.setText("Copy log")
            self._return_page = self.nb.currentIndex()
            self.nb.setCurrentIndex(2)

    def _return_from_logs(self):
        self.nb.setCurrentIndex(self._return_page)

    def _new_session(self):
        if self.busy:
            return
        self._root_text = self._output_text = self._auto_output = ""
        self._actual_csv = None
        self._completed = self._review_ready = False
        self._display_paths()
        self.tree_scan.setRowCount(0)
        self.tree_res.setRowCount(0)
        self.txt.clear()
        for metric in (self.st_patients, self.st_files, self.st_ok, self.st_fail):
            metric.set("–")
        self._reset_progress()
        self.nb.setCurrentIndex(3)
        self._set_busy(False, "Ready")

    def _make_table(self, headers, widths, stretches, aligns, empty_text):
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setSelectionBehavior(QTableWidget.SelectRows)
        t.setShowGrid(False)
        t.setMinimumHeight(110)
        t.verticalHeader().setDefaultSectionSize(34)
        t.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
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
            t._empty.setParent(t.viewport())
            t._empty.setGeometry(t.viewport().rect())
            t._empty.show()
        else:
            t._empty.hide()

    def _add_row(self, t: QTableWidget, values, colour: str | None = None) -> None:
        r = t.rowCount()
        t.insertRow(r)
        for c, v in enumerate(values):
            item = QTableWidgetItem(str(v))
            item.setToolTip(str(v))
            if c == 4 and t is self.tree_scan:   # DICOM FILES column
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if c == 2 and t is self.tree_res:    # FILES column
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if colour and t is self.tree_res and c == 3:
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
                        f'<span style="color:{colour}">{html.escape(str(text))}</span>')
        self.txt.verticalScrollBar().setValue(self.txt.verticalScrollBar().maximum())

    def _clear_log(self) -> None:
        self.txt.clear()
        self.btn_copy_log.setText("Copy log")

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.txt.toPlainText())
        self.btn_copy_log.setText("Copied")

    def _set_dot(self, colour: str) -> None:
        self.status_dot.setStyleSheet(f"color: {colour}; font-size: 9pt;")

    def _set_busy(self, busy: bool, status: str | None = None) -> None:
        self.busy = busy
        for w in self._lockable:
            w.setEnabled(not busy)
        self.var_status.setText(status or ("Working…" if busy else "Ready"))
        self._refresh_ui()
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
        self.ent_root.setToolTip(self._root_text)
        self.ent_output.setToolTip(self._output_text)
        self._refresh_ui()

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
            box = QMessageBox(self)
            box.setWindowTitle("Choose the main patient data folder")
            box.setIcon(QMessageBox.Warning)
            box.setText("This looks like an individual patient's folder.")
            box.setInformativeText("Choose the folder containing all patient folders, not a single patient. If this really is the main folder, you may continue.")
            choose = box.addButton("Choose another folder", QMessageBox.RejectRole)
            proceed = box.addButton("Use this folder anyway", QMessageBox.AcceptRole)
            box.setDefaultButton(choose)
            box.exec()
            if box.clickedButton() is not proceed:
                self._log("warn", "Folder selection needs review.")
                return True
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
        if self._actual_csv and self._actual_csv.is_file():
            confirm = QMessageBox.question(self, "Sensitive audit report",
                "This report contains original patient identifiers. Open it only in a secure environment. Continue?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if confirm == QMessageBox.Yes:
                open_in_os(self._actual_csv)
        else:
            QMessageBox.information(self, "No audit report", "No audit report is available for this session.")

    def _verify_changes(self) -> None:
        if not self._actual_csv or not self._actual_csv.is_file():
            QMessageBox.warning(self, "Report unavailable", "The audit report could not be found.")
            return
        consent = QMessageBox.question(self, "Sensitive patient information",
            "Verification displays original patient identifiers for one selected file. Only continue in a private workspace.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if consent != QMessageBox.Yes:
            return
        try:
            records = pd.read_csv(self._actual_csv, dtype=str, keep_default_na=False)
            required = {"subject_id", "path", "anonym_path"}
            if not required.issubset(records.columns) or records.empty:
                raise ValueError("No file records are available to verify.")
            records = records.to_dict("records")
        except Exception as exc:
            QMessageBox.warning(self, "Verification unavailable", str(exc))
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Verify metadata changes")
        screen = self.screen().availableGeometry()
        dialog.resize(min(780, screen.width() - 40), min(420, screen.height() - 80))
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 16, 20, 16)
        title = QLabel("Before and after")
        title.setStyleSheet(f"font-size: 18pt; font-weight: 600; color: {TEXT};")
        layout.addWidget(title)
        note = QLabel("Select a DICOM file to compare its original metadata with the processed copy on disk.")
        note.setWordWrap(True)
        layout.addWidget(note)
        picker = QComboBox()
        picker.setMinimumHeight(36)
        for i, row in enumerate(records):
            picker.addItem(f"{row['subject_id']}  ·  File {i + 1}")
        layout.addWidget(picker)
        table = QTableWidget(4, 4)
        table.setHorizontalHeaderLabels(["Metadata", "Before", "After", "Check"])
        table.verticalHeader().hide()
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setWordWrap(True)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        layout.addWidget(table, 1)
        status = QLabel()
        status.setTextFormat(Qt.PlainText)
        status.setWordWrap(True)
        layout.addWidget(status)
        warning = QLabel("This checks only the four targeted fields in the selected file, not full DICOM de-identification.")
        warning.setWordWrap(True)
        warning.setStyleSheet(f"color: {MUTED};")
        layout.addWidget(warning)
        buttons = QHBoxLayout()
        audit = make_button("Open detailed audit CSV", "link")
        audit.clicked.connect(self._open_csv)
        close = make_button("Done", "primary")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(audit)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)

        fields = [("Patient name", "PatientName"), ("Patient ID", "PatientID"),
                  ("Patient address", "PatientAddress"), ("Accession number", "AccessionNumber")]

        def within(base, relative):
            base = Path(base).resolve()
            candidate = (base / relative).resolve()
            if not candidate.is_relative_to(base) or not candidate.is_file():
                raise ValueError("A source or processed file is missing or outside the selected folder.")
            return candidate

        def compare(i):
            table.clearContents()
            row = records[i]
            try:
                before = pydicom.dcmread(within(self._root_text, row["path"]), stop_before_pixels=True,
                                         specific_tags=[k for _, k in fields], force=True)
                after = pydicom.dcmread(within(self._output_text, row["anonym_path"]), stop_before_pixels=True,
                                        specific_tags=[k for _, k in fields], force=True)
                target = row["subject_id"]
                matched = 0
                for r, (name, key) in enumerate(fields):
                    old = str(before.get(key, ""))
                    new = str(after.get(key, ""))
                    ok = bool(target) and new == target and key in after
                    matched += int(ok)
                    check = ("Matches ID" if old != new else "Already matched") if ok else "Mismatch"
                    for c, val in enumerate((name, old or "(empty)", new or "(empty)", check)):
                        item = QTableWidgetItem(val)
                        if c == 3:
                            item.setForeground(QColor(OK if ok else ERR))
                        table.setItem(r, c, item)
                table.resizeRowsToContents()
                status.setText(f"{matched}/4 fields match subject ID {target} in this file." +
                               ("" if matched == 4 else " Review this file before use."))
                status.setStyleSheet(f"color: {OK if matched == 4 else ERR}; font-weight: 600;")
            except Exception:
                status.setText("Could not compare this file. The original or processed file may be missing or unreadable.")
                status.setStyleSheet(f"color: {ERR};")
        picker.currentIndexChanged.connect(compare)
        compare(0)
        dialog.exec()

    # -------------------------------------------------------------- actions
    def _on_scan(self) -> None:
        root = self._get_root()
        if not root:
            return
        if self._warn_wrong_level(root):
            return
        self._review_ready = False
        self.review_note.setText("Scanning the selected folder…")
        self.review_output.setText("Output: " + self._output_text)
        self.tree_scan.setRowCount(0)
        for card in (self.st_patients, self.st_files, self.st_ok, self.st_fail):
            card.set("–")
        self.nb.setCurrentIndex(0)
        self._set_empty(self.tree_scan, True)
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
        self._review_ready = bool(rows and total)
        self.review_note.setText(
            ("No DICOM files were found. Go back and choose another folder." if not total else
             f"Review the {len(rows)} patient folder(s) below before continuing.")
            + (f" {skipped} previously hashed folder(s) were skipped." if skipped else "")
            + (" Some folders contain no DICOM files." if any(r[4] == 0 for r in rows) else ""))
        self._set_busy(False, f"Scan complete · {len(rows)} patient(s), {total} file(s)"
                       + (f" · {skipped} hashed folder(s) skipped" if skipped else ""))
        self._set_dot(OK)
        if not rows:
            self._set_empty(self.tree_scan, True)
            QMessageBox.warning(self, "No patients",
                                "No patient folders were found in this folder.")

    def _on_anonymize(self) -> None:
        if self.busy or not self._review_ready:
            return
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
            f"Processed copies will be written to:\n{out}\n\n"
            "The CSV audit log (with the original patient identifiers) will be "
            f"saved to:\n{csv_path}\n\nContinue?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if btn != QMessageBox.Yes:
            return

        self._completed = False
        self._actual_csv = None
        self.result_title.setText("Processing patient data")
        self.result_subtitle.setText("Keep NullPulse open until processing finishes.")
        self.result_warning.setText("")
        self.changed_note.setText("")
        self.st_processed_files.set("0")
        self.result_destination.setText("Output: " + str(out))
        self.tree_res.setRowCount(0)
        self.st_ok.set("0")
        self.st_fail.set("0")
        self.nb.setCurrentIndex(1)
        self._set_empty(self.tree_res, True)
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
        self.var_progress.setText(f"Processing DICOM files: {done}/{total}  ·  {pct}%  ·  patient {idx + 1}/{n_pat}")

    def _on_result(self, folder: str, subject: str, files: int, ok: bool, err: str) -> None:
        status = "✔ Successful" if ok else "✖ Failed"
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
        self.st_processed_files.set(str(sum(int(self.tree_res.item(r, 2).text()) for r in range(total_rows) if self.tree_res.item(r, 3).text().startswith("✔"))))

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
        self._completed = True
        self._actual_csv = Path(csv_path)
        self.result_title.setText("Completed with issues" if failed else "Processing complete")
        self.result_subtitle.setText(f"{n} patient folders reviewed by the processing engine. {total_rows} DICOM file records in the report.")
        self.changed_note.setText("Targeted changes: patient name, patient ID, patient address and accession number → subject ID.\nSelect Verify changes to compare actual original and processed DICOM metadata.")
        self.result_warning.setText(
            ("Some folders failed. Output may contain unprocessed identifiers. Review results before use. " if failed else "")
            + "Only four metadata fields were targeted; full de-identification is not verified. The audit report contains original patient identifiers.")
        self.result_destination.setText(f"Processed copies: {self._output_text}")
        self._set_busy(False, "Completed with issues" if failed else "Processing complete")
        self._set_dot(OK if not failed else ERR)

    def _on_failed(self, title: str, tb: str) -> None:
        self._log("err", f"{title}\n{tb}")
        self._reset_progress("Idle")
        if self.nb.currentIndex() == 1:
            self._completed = False
            self.result_title.setText("Processing interrupted")
            self.result_subtitle.setText("The job could not finish. Review technical details before trying again.")
            self.result_warning.setText("Partial output may contain original patient identifiers. Do not treat it as de-identified.")
        else:
            self._review_ready = False
            self.review_note.setText("Scan could not finish. Go back and check the selected folder.")
        self._set_busy(False, title)
        self._set_dot(ERR)
        last = tb.strip().splitlines()[-1] if tb.strip() else ""
        QMessageBox.critical(self, title, f"{last}\n\nSee Technical details for more information.")

    def closeEvent(self, event) -> None:
        if self.busy:
            QMessageBox.information(self, "Processing in progress", "Please allow the current operation to finish before closing NullPulse.")
            event.ignore()
            return
        event.accept()


def load_clinical_palette(app: QApplication) -> None:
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
    palette.setColor(QPalette.ToolTipBase, QColor(BG_ALT))
    palette.setColor(QPalette.ToolTipText, QColor(TEXT))
    palette.setColor(QPalette.PlaceholderText, QColor(FAINT))
    app.setPalette(palette)

    app.setFont(QFont("Segoe UI", 10))
    app.setStyleSheet(f"""
        QWidget {{ background: {BG}; color: {TEXT}; }}
        QLabel {{ background: transparent; }}
        QLineEdit {{ background: {FIELD}; border: 1px solid {BORDER}; border-radius: 5px;
                    padding: 0px 10px; font-size: 10pt; selection-background-color: {SEL}; }}
        QPushButton {{ border: 1px solid #b9c9cc; background: {BG}; color: {ACCENT};
                      padding: 0px 14px; font-weight: 600; font-size: 10pt; border-radius: 5px; }}
        QPushButton:hover {{ background: {ACCENT_HOVER}; border-color: {ACCENT}; }}
        QPushButton:focus {{ border: 1px solid {ACCENT}; }}
        QPushButton:disabled {{ color: #657781; border-color: {BORDER}; background: {BG_ALT}; }}
        QPushButton[kind="primary"] {{ background: {PRIMARY}; color: white; border-color: {PRIMARY}; }}
        QPushButton[kind="primary"]:hover {{ background: {PRIMARY_HOVER}; }}
        QPushButton[kind="primary"]:disabled {{ background: #e2e8e9; color: #687b83; border-color: #e2e8e9; }}
        QPushButton[kind="small"] {{ padding: 0px 12px; }}
        QPushButton[kind="link"] {{ border: 1px solid transparent; background: transparent; color: {ACCENT}; }}
        QPushButton[kind="link"]:hover {{ background: {ACCENT_HOVER}; }}
        QPushButton[kind="link"]:focus {{ border-color: {ACCENT}; }}
        QPushButton[kind="link"]:disabled {{ color: #657781; background: transparent; }}
        QScrollArea {{ border: none; background: {BG}; }}
        QProgressBar {{ background: #e4ecec; border: none; border-radius: 3px; }}
        QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
        QTextEdit {{ border: 1px solid {BORDER}; border-radius: 4px; padding: 8px; background: {BG_ALT}; }}
        QScrollBar:vertical {{ background: {BG_ALT}; width: 12px; }}
        QScrollBar::handle:vertical {{ background: #c4d1d4; min-height: 30px; border-radius: 5px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        QToolTip {{ background: {BG_ALT}; color: {TEXT}; border: 1px solid {BORDER}; }}
        QFrame#heroPanel {{ background: {HEADER_BG}; border: 1px solid {BORDER}; border-radius: 10px; }}
    """)


def main() -> int:
    app = QApplication(sys.argv)
    load_clinical_palette(app)
    win = App()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
