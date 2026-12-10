@echo off
setlocal
cd /d "%~dp0"
set "DOWNLOADER_PYTHON=.venv\Scripts\python.exe"
if exist ".venv314\Scripts\python.exe" set "DOWNLOADER_PYTHON=.venv314\Scripts\python.exe"
if not exist "%DOWNLOADER_PYTHON%" (
    echo Create the virtual environment and install dependencies as shown in README.md.
    exit /b 1
)
if not exist "dist\index.html" (
    echo Run npm.cmd install and npm.cmd run build as shown in README.md.
    exit /b 1
)
for /d %%D in ("%~dp0.tools\ffmpeg-*") do if exist "%%~fD\bin\ffprobe.exe" set "PATH=%%~fD\bin;%PATH%"
"%DOWNLOADER_PYTHON%" -B app.py
