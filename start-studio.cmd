@echo off
cd /d "%~dp0"
echo Perihelion Studio - http://127.0.0.1:8797/
".venv\Scripts\python.exe" -u -m perihelion.runtime.studio
if errorlevel 1 pause
