@echo off
REM Builds Reliquary.exe - a single file your friends can run without installing Python.
REM Run this from the folder holding reliquary_gui.py and reliquary_core.py.
cd /d "%~dp0"

REM Find a real Python. Prefer the "py" launcher: Windows ships a fake "python" that only
REM opens the Microsoft Store, so "python" is used only if it can actually run code.
set "PY="
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY (
    python -c "import sys" >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo Python was not found.
    echo.
    echo  1. Install it:   winget install -e --id Python.Python.3.13
    echo  2. Close this window, open a NEW terminal, and run build_exe.bat again from there.
    echo  3. Still failing? Settings ^> Apps ^> Advanced app settings ^> App execution aliases,
    echo     turn off "python.exe" and "python3.exe", then try again.
    echo.
    pause
    exit /b 1
)
echo Using Python:
%PY% --version

REM Windows won't let the exe be replaced while it's running
tasklist /fi "imagename eq Reliquary.exe" 2>nul | find /i "Reliquary.exe" >nul && (
    echo.
    echo Reliquary.exe is running - close it, then run build_exe.bat again.
    pause
    exit /b 1
)

echo Installing PyInstaller (the version in requirements-dev.txt, same as the GitHub build)...
%PY% -m pip install -r requirements-dev.txt || goto :error

echo Building...
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --distpath . ^
    --name Reliquary ^
    --icon reliquary.ico ^
    --add-data "reliquary.ico;." ^
    --add-data "reliquary.png;." ^
    --add-data "CHANGELOG.md;." ^
    --hidden-import reliquary_core ^
    reliquary_gui.py || goto :error

rmdir /s /q build 2>nul
del /q Reliquary.spec 2>nul

echo.
echo Done: Reliquary.exe is in this folder.
echo Put it in its own folder before sharing - it saves its settings and price cache next to itself.
pause
exit /b 0

:error
echo.
echo Build failed - see the messages above.
pause
exit /b 1
