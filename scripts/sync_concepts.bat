@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo 请先双击根目录 run.bat 初始化虚拟环境。
    pause
    exit /b 1
)

echo ============================================================
echo   [步骤 1/2] 增量给活跃涨停股打现代概念标 (东财 F10，含华为昇腾/算力/低空经济)
echo   支持断点续传：首次约 1 分钟，以后每天仅补抓新涨停股需几秒钟
echo ============================================================
".venv\Scripts\python.exe" -m src.concept_sync --source f10 --days 90 --workers 6
pause
