@echo off
REM ============================================================
REM  DEBUG build: same as build_exe_onedir.bat but WITH a console window, so every
REM  print / error is visible. Use it when the normal exe closes immediately.
REM  onedir = exe + _internal folder. Starts faster, and is less likely to be
REM  blocked by antivirus or broken by copying than a single-file exe.
REM  Output: release\ESS_STATION\  and  release\ESS_STATION.zip  (copy the zip to other PCs)
REM ============================================================
setlocal
cd /d "%~dp0"

for %%F in (ESS_STATION.py station_runner.py log_merge.py route_check.py run_ras_sequence.py chamber_control.py station_schedule.json ess.ico) do (
    if not exist "%%F" (
        echo [ERROR] %%F not found in %CD%
        pause
        exit /b 1
    )
)

echo === Installing build tools ===
python -m pip install --upgrade pyinstaller customtkinter watchdog || goto :fail

echo === Building ===
python -m PyInstaller --noconfirm --clean --onedir --console ^
    --name ESS_STATION_debug ^
    --icon ess.ico ^
    --add-data "ess.ico;." ^
    --collect-data customtkinter ^
    --collect-submodules watchdog ^
    --hidden-import run_ras_sequence ^
    --hidden-import chamber_control ^
    --hidden-import log_merge ^
    --hidden-import route_check ^
    ESS_STATION.py || goto :fail

echo === Collecting release folder ===
set OUT=release\ESS_STATION_debug
if exist "%OUT%" rmdir /s /q "%OUT%"
xcopy /e /i /y /q dist\ESS_STATION_debug "%OUT%" >nul || goto :fail
copy /y station_schedule.json "%OUT%\" >nul
if exist chamber_profile.json copy /y chamber_profile.json "%OUT%\" >nul
if exist limits.json copy /y limits.json "%OUT%\" >nul
if exist pzm_limits.json copy /y pzm_limits.json "%OUT%\" >nul
if exist params xcopy /e /i /y /q params "%OUT%\params" >nul

echo.
echo Done: %CD%\%OUT%\ESS_STATION.exe
echo Run ESS_STATION_debug.exe - the console window shows the error if it crashes.
pause
exit /b 0

:fail
echo [ERROR] build failed
pause
exit /b 1
