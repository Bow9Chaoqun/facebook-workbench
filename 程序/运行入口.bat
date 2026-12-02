@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "FB_PYTHON=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%FB_PYTHON%" goto bundled
py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if not errorlevel 1 goto systempython
echo 未找到可用的 Python 3.10 或更新版本。
exit /b 1
:bundled
"%FB_PYTHON%" %*
exit /b %ERRORLEVEL%
:launcher
py -3 %*
exit /b %ERRORLEVEL%
:systempython
python %*
exit /b %ERRORLEVEL%
