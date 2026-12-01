@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 首次运行，正在创建 Python 虚拟环境 (.venv)...
    where py >nul 2>nul
    if %errorlevel%==0 (
        py -3 -m venv .venv
    ) else (
        python -m venv .venv
    )
    if errorlevel 1 (
        echo [错误] 未检测到 Python 3，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
        pause
        exit /b 1
    )
    echo [2/3] 正在安装依赖包 (akshare / streamlit / plotly / pandas)...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接后重试。
        pause
        exit /b 1
    )
)

echo [3/3] 正在启动 A股短线连板接力复盘台...
echo 如未自动跳转，请在浏览器打开: http://127.0.0.1:8501
".venv\Scripts\python.exe" -m streamlit run app.py --server.port 8501 --server.address 127.0.0.1 --browser.gatherUsageStats false
pause
