@echo off
REM ============================================================
REM  Build ESS_STATION (Windows, PyInstaller, --onedir)
REM  onedir = exe + _internal folder: starts faster, fewer antivirus / copy problems.
REM  Output: release\ESS_STATION\  and  release\ESS_STATION.zip  (copy the zip to other PCs)
REM  Put this file in the same folder as:
REM    ESS_STATION.py  station_runner.py  log_merge.py  route_check.py
REM    run_ras_sequence.py  chamber_control.py  station_schedule.json  ess.ico  params\
REM  The folder path may contain spaces or ( ) - no problem.
REM ============================================================
setlocal EnableExtensions
cd /d "%~dp0"
title Build ESS_STATION
echo Folder: "%~dp0"

REM ---- check Python ----
where python >nul 2>nul
if errorlevel 1 goto :nopython
python --version

REM ---- check files (no current-dir variable inside the loop, so a ")" in the path is safe) ----
set "MISSING="
for %%F in (ESS_STATION.py station_runner.py log_merge.py route_check.py run_ras_sequence.py chamber_control.py station_schedule.json limits.json ess.ico) do if not exist "%%~F" call set "MISSING=%%MISSING%% %%~F"
if defined MISSING goto :missing

echo === Installing build tools ===
python -m pip install --upgrade pyinstaller customtkinter watchdog
if errorlevel 1 goto :fail

echo === Building ===
python -m PyInstaller --noconfirm --clean --onedir --noconsole ^
    --name ESS_STATION ^
    --icon ess.ico ^
    --add-data "ess.ico;." ^
    --collect-data customtkinter ^
    --collect-submodules watchdog ^
    --hidden-import run_ras_sequence ^
    --hidden-import chamber_control ^
    --hidden-import log_merge ^
    --hidden-import route_check ^
    ESS_STATION.py
if errorlevel 1 goto :fail

echo === Collecting release folder ===
set "OUT=release\ESS_STATION"
if exist "%OUT%" rmdir /s /q "%OUT%"
if exist "release\ESS_STATION.zip" del /q "release\ESS_STATION.zip"
xcopy /e /i /y /q "dist\ESS_STATION" "%OUT%" >nul
if errorlevel 1 goto :fail
copy /y "station_schedule.json" "%OUT%\" >nul
if exist "chamber_profile.json" copy /y "chamber_profile.json" "%OUT%\" >nul
if exist "limits.json" copy /y "limits.json" "%OUT%\" >nul
if exist "pzm_limits.json" copy /y "pzm_limits.json" "%OUT%\" >nul
if exist "params" xcopy /e /i /y /q "params" "%OUT%\params" >nul
if exist "bridge_check.bat" copy /y "bridge_check.bat" "%OUT%\" >nul
if exist "bridge_check.ps1" copy /y "bridge_check.ps1" "%OUT%\" >nul
echo === Zipping for transfer ===
REM antivirus / indexing may still hold a just-copied file: wait and retry up to 5 times
powershell -NoProfile -Command "$ok=$false; for($i=1;$i -le 5 -and -not $ok;$i++){ Start-Sleep -Seconds 3; try { Compress-Archive -Path 'release\ESS_STATION' -DestinationPath 'release\ESS_STATION.zip' -Force -ErrorAction Stop; $ok=$true } catch { Write-Host ('  zip attempt '+$i+' failed: '+$_.Exception.Message) } }; if(-not $ok){ exit 1 }"
if errorlevel 1 goto :zipfail

echo.
echo ===== DONE =====
echo %~dp0%OUT%\ESS_STATION.exe
echo Copy release\ESS_STATION.zip to the other PC and extract it there
echo (keep the _internal folder next to ESS_STATION.exe).
echo json settings / params / logs are read from the exe folder - edit them there, no rebuild needed.
goto :end

:zipfail
echo.
echo [WARN] the exe was built, but release\ESS_STATION.zip could not be created
echo        (a file was locked by another program, usually antivirus scanning).
echo        Run this bat again, or zip the folder release\ESS_STATION yourself
echo        (right click - Send to - Compressed folder).
goto :end

:nopython
echo [ERROR] python not found. Install Python 3 and tick "Add python.exe to PATH".
goto :end

:missing
echo [ERROR] missing file(s):%MISSING%
echo         in folder "%~dp0"
echo         Extract the WHOLE zip (do not run the bat from inside the zip window).
goto :end

:fail
echo.
echo [ERROR] build failed - see the messages above.

:end
echo.
pause
endlocal
