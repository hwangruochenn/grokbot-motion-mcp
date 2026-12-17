@echo off
setlocal
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
"%PY%" -u -X utf8 -m perihelion.card_retrieval.rebuild --enrich --workers 3
if errorlevel 1 goto done
"%PY%" -u -X utf8 -m perihelion.card_retrieval.rebuild --index
:done
pause
