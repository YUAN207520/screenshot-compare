@echo off
setlocal
chcp 65001 >nul
title 打包 多截图批量对比工具

set "PY=%LOCALAPPDATA%\Programs\Python\Python39\python.exe"
if not exist "%PY%" (
    where python >nul 2>nul && set "PY=python"
)
if not exist "%PY%" (
    echo [错误] 未找到 Python 解释器。
    pause
    exit /b 1
)

echo [1/3] 检查依赖…
"%PY%" -c "import PySide6, PIL, numpy, PyInstaller" 2>nul
if errorlevel 1 (
    echo 缺少依赖，正在安装…
    "%PY%" -m pip install -r requirements.txt pyinstaller || goto :fail
)

echo [2/3] 清理旧构建…
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [3/3] 开始打包…
"%PY%" -m PyInstaller app.spec --noconfirm || goto :fail

echo.
echo 打包完成： dist\多截图批量对比工具\多截图批量对比工具.exe
echo 提示：可将 platform-tools（含 adb.exe）放到 exe 同目录，程序会自动识别。
echo.
pause
exit /b 0

:fail
echo.
echo [失败] 打包过程出错，请查看上方日志。
pause
exit /b 1