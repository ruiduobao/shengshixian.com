@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>nul
cd /d "%~dp0"

set "PY="
where py >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo [CTAmap] 未找到 Python 3，请先安装 Python 3 并加入 PATH（或使用 py -3）。
  if "%~1"=="" pause >nul
  exit /b 1
)

set "PYTHONIOENCODING=utf-8"
%PY% "%~dp0tools\open_site.py" %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
  echo.
  echo [CTAmap] 打开失败（退出码 %RC%）。请按上面的中文提示处理。
  if "%~1"=="" pause >nul
  exit /b %RC%
)

if "%~1"=="" timeout /t 2 /nobreak >nul 2>nul
exit /b 0
