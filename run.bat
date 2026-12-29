@echo off
REM ===========================================================================
REM  JIO JODU52040 — One-Click Windows Launcher
REM  WARNING: Tested ONLY on JIO JODU52040 (HW_V1.3) on firmware
REM           JODU52040_REL_07_27_00_S. Use on other models/versions at your own risk.
REM  Copyright (C) 2026 abhishekcs0 | SPDX-License-Identifier: GPL-3.0-or-later
REM ===========================================================================
cd /d "%~dp0"

REM Optional: if you placed Android platform-tools in an "adb\" folder beside this file, use it automatically
if exist "%~dp0adb\adb.exe" set "PATH=%~dp0adb;%PATH%"

echo.
echo  ===========================================================================
echo   JIO JODU52040 -- ONE-CLICK SETUP LAUNCHER
echo   WARNING: Tested ONLY on JODU52040 (HW_V1.3) / JODU52040_REL_07_27_00_S!
echo  ===========================================================================
echo   1. Power on the ODU and connect it to this PC with a USB cable.
echo   2. If ADB is not enabled yet, hold RESET for 3-5 seconds until LEDs blink.
echo   3. Wait a moment, then press any key or let this script auto-detect ADB.
echo  ===========================================================================
echo.

where adb >nul 2>nul
if errorlevel 1 (
  echo [!] "adb.exe" was not found in PATH or in "%~dp0adb\".
  echo     Download Android Platform-Tools: https://developer.android.com/tools/releases/platform-tools
  echo     Extract it, then copy adb files into "%~dp0adb\" or add it to PATH.
  echo.
  pause
  exit /b 1
)

set PYEXE=
where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE where py >nul 2>nul && set "PYEXE=py -3"
if not defined PYEXE (
  echo [!] Python 3 was not found.
  echo     Download from https://www.python.org/downloads/
  echo     IMPORTANT: Tick "Add python.exe to PATH" during installation.
  echo.
  pause
  exit /b 1
)

echo [*] Starting JODU52040_SETUP.py %*
echo.
%PYEXE% JODU52040_SETUP.py %*
echo.
pause
