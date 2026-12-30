@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0" || goto failed
set "mode="
if not "%~2"=="" goto usage
if /i "%~1"=="--check" set "mode=--check"
if not "%~1"=="" if not defined mode goto usage
if exist ".venv\Scripts\python.exe" goto ready
py -3 -I -B -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if not errorlevel 1 goto launcher
python -I -B -c "import sys; sys.exit(sys.version_info < (3,10))" >nul 2>&1
if errorlevel 1 goto missing
python -I -B -X utf8 scripts\source_launcher.py --bootstrap %mode%
goto result
:launcher
py -3 -I -B -X utf8 scripts\source_launcher.py --bootstrap %mode%
goto result
:ready
".venv\Scripts\python.exe" -I -B -X utf8 scripts\source_launcher.py %mode%
:result
set "result=%errorlevel%"
if "%result%"=="0" exit /b 0
if "%~1"=="" pause
exit /b %result%
:missing
echo Please install Python 3.10+ and enable the Python launcher or PATH.
goto failed
:usage
echo Usage: run.bat [--check]
exit /b 2
:failed
if "%~1"=="" pause
exit /b 1
