@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || goto failed
if not exist "scripts\light_launcher.py" goto incomplete
set "mode="
if /i "%~1"=="--check" set "mode=--check"
py -3 -I -B -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if not errorlevel 1 goto launcher
python -I -B -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if errorlevel 1 goto missing
python -I -B scripts\light_launcher.py %mode%
goto result
:launcher
py -3 -I -B scripts\light_launcher.py %mode%
:result
if errorlevel 1 goto failed
exit /b 0
:missing
echo Please install Python 3.10+ and enable the Python launcher or PATH.
goto failed
:incomplete
echo Extract the complete light ZIP before starting.
:failed
echo See README.md for help. Do not remove your data folder.
pause
exit /b 1
