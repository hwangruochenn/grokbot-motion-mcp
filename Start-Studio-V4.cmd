@echo off
setlocal
cd /d "%~dp0"
set DOTNET_CLI_TELEMETRY_OPTOUT=1
set VSCODE_TELEMETRY_LEVEL=off
set OTEL_SDK_DISABLED=true
echo Perihelion Studio - keep this window open
echo http://127.0.0.1:8797/?v4
start "" /min powershell.exe -NoProfile -Command "for($i=0;$i -lt 30;$i++){try{if((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8797/v4-projects -Headers @{'X-Studio'='creator'}).StatusCode -eq 200){Start-Process 'http://127.0.0.1:8797/?v4';break}}catch{};Start-Sleep -Seconds 1}"
".venv\Scripts\python.exe" -u -X utf8 -m perihelion.runtime.studio
if errorlevel 1 pause

