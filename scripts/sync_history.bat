@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo 请先双击根目录 run.bat 初始化虚拟环境。
    pause
    exit /b 1
)

echo ============================================================
echo   A股全市场近3年日线历史底座同步 (Baostock -^> DuckDB)
echo   支持断点续传：随时可按 Ctrl+C 暂停，下次运行自动继续
echo ============================================================
".venv\Scripts\python.exe" -m src.history_sync --years 3
pause
