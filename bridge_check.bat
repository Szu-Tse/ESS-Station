@echo off
REM  One-click ras-https-bridge check. Keep bridge_check.ps1 and station_schedule.json in this folder.
REM  Read-only: nothing is staged or started on the sequencer. Report: bridge_check_logs\
cd /d "%~dp0"
title ESS bridge check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0bridge_check.ps1"
if errorlevel 9009 (
  echo PowerShell not found.
  pause
)
