@echo off
rem Builds dist\PS2Loader.exe. Needs a recent Python 3 on the PATH.
cd /d "%~dp0"
if not exist venv python -m venv venv
venv\Scripts\python -m pip install --quiet --upgrade pyinstaller pillow
venv\Scripts\python -m PyInstaller --noconfirm --distpath dist --workpath work PS2Loader.spec
echo.
echo Done: dist\PS2Loader.exe
