@echo off
rem Windows 启动器：内置依赖，无需 pip install
setlocal
set "DIR=%~dp0"
set "PYTHONPATH=%DIR%vendor;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
chcp 65001 >nul

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%DIR%tg_download.py" %*
  goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python "%DIR%tg_download.py" %*
  goto :done
)
echo 错误: 未找到 Python，请先安装 Python 3.9+ 并勾选 "Add python.exe to PATH"
pause
exit /b 1

:done
if not "%errorlevel%"=="0" pause
endlocal
