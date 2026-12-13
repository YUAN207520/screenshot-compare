@echo off
setlocal
rem 启动多截图批量对比工具，自动定位 64 位 Python 3.9（已装 PySide6）
set "PY=%LOCALAPPDATA%\Programs\Python\Python39\python.exe"
if not exist "%PY%" (
    where python >nul 2>nul && set "PY=python"
)
if not exist "%PY%" (
    echo [错误] 未找到 Python 解释器，请安装 Python 3.9 64 位。
    pause
    exit /b 1
)
"%PY%" "%~dp0main.py" %*
if errorlevel 1 pause