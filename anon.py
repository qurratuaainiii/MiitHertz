#!/usr/bin/env python3
"""
Anonymize DICOM patient cohorts under a master root folder.

Structure:
  <master_root>/
    <patient_folder>/          # e.g. "Test GL-005"
      <imaging_set_folder>/    # e.g. "GL-005_FLAIR" -> type = "FLAIR"
        *.dcm

Extracts sensitive metadata, rewrites tags to the subject ID (patient folder id),
renames imaging-set subfolders only (root patient folder names are kept),
and writes a CSV audit log.

Patient Name / Patient ID / Address / Accession are set to the subject ID
(e.g. GL-040), not a random string — so uploads can match the registered subject.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import pydicom
from tqdm import tqdm

try:
    from colorama import Fore, Style, init as colorama_init

    colorama_init(autoreset=True)
    USE_COLOR = True
except ImportError:
    USE_COLOR = False

# DICOM keyword -> CSV column (extract .value only, never the DataElement repr)
SENSITIVE_FIELDS: dict[str, str] = {
    "patient_name": "PatientName",
    "patient_id": "PatientID",
    "patient_address": "PatientAddress",
    "accession_number": "AccessionNumber",
}
# Matches a bare random-id folder like "qSymSsIKzd" (previous buggy root rename)
ANONYM_ID_FOLDER_RE = re.compile(r"^[A-Za-z0-9]{10}$")
# Prefer an embedded subject token like GL-040 inside names such as "Test GL-040"
SUBJECT_ID_RE = re.compile(r"(GL-\d+)", re.IGNORECASE)


def dicom_value_to_str(value: Any) -> str:
    """Convert a DICOM element value to plain text."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace").strip()
    if isinstance(value, (list, tuple)):
        parts = [dicom_value_to_str(item) for item in value]
        return "\\".join(part for part in parts if part)
    return str(value).strip()


def read_sensitive_metadata(dcm_path: Path) -> dict[str, str]:
    ds = pydicom.dcmread(dcm_path, force=True)
    metadata: dict[str, str] = {}
    for column, keyword in SENSITIVE_FIELDS.items():
        if keyword in ds:
            metadata[column] = dicom_value_to_str(ds[keyword].value)
        else:
            metadata[column] = ""
    return metadata


def write_anonymized_metadata(dcm_path: Path, subject_id: str) -> None:
    """Overwrite sensitive tags with the subject ID (keeps tags present for Type 2)."""
    ds = pydicom.dcmread(dcm_path, force=True)
    ds.PatientName = subject_id
    ds.PatientID = subject_id
    if (0x0010, 0x1040) in ds:
        ds.PatientAddress = subject_id
    else:
        ds.add_new(0x0010, 0x1040, "LO", subject_id)
    if (0x0008, 0x0050) in ds:
        ds.AccessionNumber = subject_id
    else:
        ds.add_new(0x0008, 0x0050, "SH", subject_id)
    ds.save_as(dcm_path)


def imaging_type_from_folder(folder_name: str) -> str:
    """Imaging type is the segment after the last underscore (e.g. GL-005_FLAIR -> FLAIR)."""
    if "_" not in folder_name:
        return folder_name
    return folder_name.rsplit("_", 1)[-1]


def subject_id_from_folder(folder_name: str) -> str:
    """
    Subject ID used for Patient Name / Patient ID (and related tags).

    - "GL-040" -> "GL-040"
    - "Test GL-005" -> "GL-005"
    - otherwise the folder name itself
    """
    match = SUBJECT_ID_RE.search(folder_name)
    if match:
        prefix, number = match.group(1).split("-", 1)
        return f"{prefix.upper()}-{number}"
    return folder_name


def looks_like_anonym_id_folder(name: str) -> bool:
    """True for bare 10-char hashes previously used as root patient folder names."""
    if SUBJECT_ID_RE.fullmatch(name):
        return False
    return bool(ANONYM_ID_FOLDER_RE.fullmatch(name))


def discover_patient_folders(master_root: Path) -> list[Path]:
    """
    Discover root patient folders. Skip bare anonym_id folders left by older runs
    so re-runs do not re-hash already renamed roots.
    """
    folders: list[Path] = []
    skipped: list[str] = []
    for p in sorted(master_root.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        if looks_like_anonym_id_folder(p.name):
            skipped.append(p.name)
            continue
        folders.append(p)
    if skipped:
        print(
            f"Skipping {len(skipped)} already-hashed root folder(s) "
            f"(restore them from anonymization_log.csv folder_name if needed)."
        )
    return folders


def collect_dicom_files(patient_folder: Path) -> list[Path]:
    files: list[Path] = []
    for path in patient_folder.rglob("*"):
        if path.is_file() and path.suffix.lower() in {".dcm", ".dicom"}:
            files.append(path)
    return sorted(files)


def relative_from_master(master_root: Path, path: Path) -> str:
    return path.relative_to(master_root).as_posix()


def build_anonym_relative_path(
    rel_path: str,
    imaging_folder_map: dict[str, str],
) -> str:
    """Keep root patient folder name; only swap imaging-set folder segment."""
    parts = Path(rel_path).parts
    if not parts:
        return rel_path
    new_parts = list(parts)
    if len(new_parts) >= 2 and new_parts[1] in imaging_folder_map:
        new_parts[1] = imaging_folder_map[new_parts[1]]
    return Path(*new_parts).as_posix()


def status_label(success: bool) -> str:
    if USE_COLOR:
        if success:
            return f"{Fore.GREEN}Successful{Style.RESET_ALL}"
        return f"{Fore.RED}Fail{Style.RESET_ALL}"
    return "Successful" if success else "Fail"


def process_patient(
    master_root: Path,
    patient_folder: Path,
    pbar: tqdm,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    folder_name = patient_folder.name
    subject_id = subject_id_from_folder(folder_name)
    dicom_files = collect_dicom_files(patient_folder)
    rows: list[dict[str, Any]] = []
    patient_ok = True
    error_message: str | None = None

    # Only rename imaging-set subfolders under the patient root.
    # Never rename the patient root itself (that caused GL-* -> hash mess-ups).
    imaging_dirs: dict[Path, str] = {}
    for dcm_path in dicom_files:
        imaging_dir = dcm_path.parent
        if imaging_dir == patient_folder:
            # DICOMs sitting directly in the patient folder — leave folder name alone.
            continue
        if imaging_dir not in imaging_dirs:
            img_type = imaging_type_from_folder(imaging_dir.name)
            imaging_dirs[imaging_dir] = f"{subject_id}_{img_type}"

    imaging_folder_map = {
        old.name: new_name for old, new_name in imaging_dirs.items()
    }

    for dcm_path in dicom_files:
        rel_path = relative_from_master(master_root, dcm_path)
        imaging_folder = dcm_path.parent.name
        imaging_type = (
            imaging_type_from_folder(imaging_folder)
            if dcm_path.parent != patient_folder
            else ""
        )
        row: dict[str, Any] = {
            "folder_name": folder_name,
            "subject_id": subject_id,
            "imaging_type": imaging_type,
            "imaging_set_folder": (
                imaging_folder if dcm_path.parent != patient_folder else ""
            ),
            # anonym_id kept for older CSV / restore tooling; same as subject_id
            "anonym_id": subject_id,
            "path": rel_path,
        }
        try:
            meta = read_sensitive_metadata(dcm_path)
            row.update(meta)
            write_anonymized_metadata(dcm_path, subject_id)
            row["status"] = "ok"
        except Exception as exc:
            patient_ok = False
            error_message = str(exc)
            row["status"] = f"error: {exc}"
            for key in SENSITIVE_FIELDS:
                row.setdefault(key, "")

        row["anonym_path"] = build_anonym_relative_path(
            rel_path,
            imaging_folder_map,
        )
        rows.append(row)
        pbar.update(1)

    if patient_ok:
        try:
            for old_dir, new_name in imaging_dirs.items():
                # Guard: never rename the root patient folder as an "imaging" folder.
                if old_dir == patient_folder or old_dir.resolve() == patient_folder.resolve():
                    raise RuntimeError(
                        f"Refusing to rename root patient folder as imaging set: {old_dir}"
                    )
                new_dir = old_dir.parent / new_name
                if new_dir.exists() and new_dir != old_dir:
                    raise FileExistsError(
                        f"Target imaging folder already exists: {new_dir}"
                    )
                if old_dir != new_dir:
                    old_dir.rename(new_dir)
            # Root patient folder (e.g. GL-035) is intentionally NOT renamed.
        except Exception as exc:
            patient_ok = False
            error_message = str(exc)

    pbar.set_postfix_str(status_label(patient_ok), refresh=False)
    return rows, patient_ok, error_message


def restore_root_folders_from_log(master_root: Path, log_csv: Path) -> int:
    """
    Undo buggy root renames: rename <anonym_id>/ back to <folder_name>/ using the audit CSV.
    Imaging-set subfolders and DICOM tags are left as-is.
    """
    if not log_csv.is_file():
        print(f"Error: audit log not found: {log_csv}", file=sys.stderr)
        return 1

    df = pd.read_csv(log_csv)
    if "folder_name" not in df.columns or "anonym_id" not in df.columns:
        print("Error: CSV must contain folder_name and anonym_id columns.", file=sys.stderr)
        return 1

    mapping = (
        df[["folder_name", "anonym_id"]]
        .dropna()
        .drop_duplicates()
        .itertuples(index=False, name=None)
    )

    restored = 0
    skipped = 0
    failed = 0

    print(f"Restoring root folders under: {master_root}")
    print(f"Using audit log: {log_csv}\n")

    for folder_name, anonym_id in mapping:
        folder_name = str(folder_name)
        anonym_id = str(anonym_id)
        src = master_root / anonym_id
        dst = master_root / folder_name

        if not src.is_dir():
            skipped += 1
            continue
        if dst.exists():
            print(f"  Fail: cannot restore {anonym_id} -> {folder_name} (target exists)")
            failed += 1
            continue
        try:
            src.rename(dst)
            print(f"  Restored: {anonym_id} -> {folder_name}")
            restored += 1
        except Exception as exc:
            print(f"  Fail: {anonym_id} -> {folder_name}: {exc}")
            failed += 1

    print(f"\nRestore summary: {restored} restored, {skipped} skipped, {failed} fail")
    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Anonymize DICOM cohorts under a master root folder."
    )
    parser.add_argument(
        "master_root",
        type=Path,
        help="Master folder containing one subdirectory per patient.",
    )
    parser.add_argument(
        "-o",
        "--output-csv",
        type=Path,
        default=None,
        help="CSV audit log path (default: <master_root>/anonymization_log.csv).",
    )
    parser.add_argument(
        "--restore-roots",
        action="store_true",
        help=(
            "Undo prior root-folder hashing: rename anonym_id folders back to "
            "original folder_name using the audit CSV. Does not re-run anonymization."
        ),
    )
    args = parser.parse_args()

    master_root = args.master_root.resolve()
    if not master_root.is_dir():
        print(f"Error: master root is not a directory: {master_root}", file=sys.stderr)
        return 1

    output_csv = (
        args.output_csv.resolve()
        if args.output_csv
        else master_root / "anonymization_log.csv"
    )

    if args.restore_roots:
        return restore_root_folders_from_log(master_root, output_csv)

    patient_folders = discover_patient_folders(master_root)
    if not patient_folders:
        print(f"No patient folders found under: {master_root}")
        return 1

    all_rows: list[dict[str, Any]] = []
    patient_results: list[tuple[str, bool, str | None]] = []

    print(f"Master root: {master_root}")
    print(f"Patients found: {len(patient_folders)}")
    print("Tag overwrite ID: subject_id from patient folder (not random)\n")

    for patient_folder in patient_folders:
        folder_name = patient_folder.name
        dicom_count = len(collect_dicom_files(patient_folder))
        desc = f"{folder_name}"

        with tqdm(
            total=dicom_count,
            desc=desc,
            unit="dcm",
            dynamic_ncols=True,
            leave=True,
        ) as pbar:
            rows, ok, err = process_patient(
                master_root,
                patient_folder,
                pbar,
            )
            all_rows.extend(rows)
            patient_results.append((folder_name, ok, err))

    df = pd.DataFrame(all_rows)
    column_order = [
        "folder_name",
        "subject_id",
        "anonym_id",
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
    existing = [c for c in column_order if c in df.columns]
    extra = [c for c in df.columns if c not in existing]
    df = df[existing + extra]
    df.to_csv(output_csv, index=False)

    successful = sum(1 for _, ok, _ in patient_results if ok)
    failed = len(patient_results) - successful

    print()
    if USE_COLOR:
        print(
            f"Summary: {Fore.GREEN}{successful} Successful{Style.RESET_ALL}, "
            f"{Fore.RED}{failed} Fail{Style.RESET_ALL} "
            f"(of {len(patient_results)} patients)"
        )
    else:
        print(f"Summary: {successful} Successful, {failed} Fail (of {len(patient_results)} patients)")

    if failed:
        print("\nFailed patients:")
        for name, ok, err in patient_results:
            if not ok:
                detail = f" — {err}" if err else ""
                print(f"  - {name}{detail}")

    print(f"\nAudit log saved to: {output_csv}")
    print(f"Total DICOM rows: {len(df)}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
