@echo off
REM Build "DeID by MiitHertz.exe" (no Python needed on the target PC).
REM Run this by double-clicking, in the folder that has anon.py and anon_gui.py.

if not exist anon.py (echo anon.py not found in this folder & pause & exit /b 1)
if not exist anon_gui.py (echo anon_gui.py not found in this folder & pause & exit /b 1)

python -m venv .buildenv
call .buildenv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt

pyinstaller --noconfirm --clean --onefile --windowed ^
  --name "DeID by MiitHertz" ^
  --collect-submodules pydicom ^
  anon_gui.py

echo.
echo Done. Your app is: dist\DeID by MiitHertz.exe
pause
