@echo off
rem Builds dist\PixelTag.exe, a single-file Windows app.
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" echo Creating the virtual environment...
if not exist "%PY%" py -3 -m venv .venv 2>nul
if not exist "%PY%" python -m venv .venv
if not exist "%PY%" goto failed

echo Checking requirements...
"%PY%" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto failed

"%PY%" -c "import PyInstaller" 2>nul
if not errorlevel 1 goto build
echo Installing PyInstaller...
"%PY%" -m pip install --disable-pip-version-check -q pyinstaller
if errorlevel 1 goto failed

:build
set "OPTIONS=--noconfirm --windowed --onefile --name PixelTag --collect-all customtkinter"
"%PY%" -c "import tkinterdnd2" 2>nul
if not errorlevel 1 set "OPTIONS=%OPTIONS% --collect-all tkinterdnd2"
if exist icon.ico set "OPTIONS=%OPTIONS% --icon=icon.ico"

rem Remove the old file first, so a failed build can never look like a new one.
if exist dist\PixelTag.exe del /q dist\PixelTag.exe
if exist dist\PixelTag.exe echo PixelTag.exe is still running. Close it and run this script again.
if exist dist\PixelTag.exe goto failed

echo Building PixelTag.exe. This can take a few minutes...
"%PY%" -m PyInstaller %OPTIONS% main.py
if errorlevel 1 goto failed
if not exist dist\PixelTag.exe goto failed

echo.
echo Done: %CD%\dist\PixelTag.exe
pause
exit /b 0

:failed
echo.
echo Build failed. The messages above say why.
pause
exit /b 1
