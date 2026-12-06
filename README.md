# NullPulse by MiitHertz

Desktop GUI tool (Tkinter) that anonymizes DICOM MRI patient cohorts.
**Your original folders are never modified** — the tool copies the master
folder to an output folder first, then anonymizes only the copy.

## How it works

1. Choose a **master root folder** containing one subfolder per patient:
   ```
   type1-mri-drng/            <- master root (imaging-set layout)
     Test GL-005/
       GL-005_FLAIR/ *.dcm
       GL-005_T1C/   *.dcm
       GL-005_T2/    *.dcm

   type2-mri-drng/            <- master root (flat layout)
     Test GL-006/
       Img1.dcm
       Img2.dicom
   ```
2. Choose an **output folder** (default: `<master_root>_anonymized`).
3. **Scan / Preview** — read-only table of patients, layout, imaging sets, DICOM counts.
4. **Anonymize** — copies the whole master folder to the output folder, then
   rewrites PatientName / PatientID / PatientAddress / AccessionNumber to the
   subject ID (e.g. `GL-005`) **in the copy only**. Imaging-set subfolders are
   renamed to `<subject_id>_<type>`.
5. An audit log `anonymization_log.csv` is written **inside the output folder**
   with the original patient identifiers (so you can trace/restore them).

All anonymization logic lives in `anon.py` (unchanged, CLI-capable).
The GUI wrapper is `anon_gui.py`.

## Run

```bash
pip install -r requirements.txt
python anon_gui.py
```

## Build a Windows .exe

```bash
pip install pyinstaller
pyinstaller --noconfirm --windowed --onefile --name DICOMAnonymizer --collect-all pydicom anon_gui.py
```

The exe appears at `dist/DICOMAnonymizer.exe` (allow 10–30 s on first launch).

## Notes

- The CSV audit log contains **original patient identifiers** — store it securely.
- Sample data in `dummy-layouts/` is dummy data and is not tracked by git.
