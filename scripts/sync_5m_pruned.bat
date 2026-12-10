@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo 请先双击根目录 run.bat 初始化虚拟环境。
    pause
    exit /b 1
)

echo ============================================================
echo   [步骤 2/2] 剪枝拉取主线分歧日 5 分钟 K 线 + VWAP 主动性打分
echo   仅针对「3日确认主线题材」的「核心涨幅前3/高标」在「分歧日」拉取
echo ============================================================
".venv\Scripts\python.exe" -m src.theme_engine --days 180
pause
