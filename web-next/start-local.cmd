@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo [CTAmap] 未找到 Python 3，请先安装并加入 PATH。
  exit /b 1
)

if not exist "logs" mkdir "logs"

call :ensure 8911 "API-backend"
call :ensure 8912 "Preview"

echo.
echo [CTAmap] 本地地址（仅 127.0.0.1，不发布公网）:
echo   API / 开发数据服务 : http://127.0.0.1:8911/
echo   本地预览（新站+旧站）: http://127.0.0.1:8912/
echo   健康检查           : http://127.0.0.1:8912/__ctamap/health
echo   Vite 开发页（可选）: http://127.0.0.1:8910/
echo   日志               : %CD%\logs\8911.log 与 logs\8912.log
echo.
echo 说明：不会终止或覆盖已有进程；静态资源逐请求读取，改动无需重启。
echo       server\*.py 改动后请关闭对应窗口并重新运行本脚本（或使用 --reload）。
timeout /t 2 /nobreak >nul 2>nul
exit /b 0

:ensure
set "PORT=%~1"
set "LABEL=%~2"
%PY% "server\serve.py" --port %PORT% --check >nul 2>nul
set "RC=%ERRORLEVEL%"
if "%RC%"=="10" (
  echo [跳过] %LABEL% 127.0.0.1:%PORT% 已有本服务运行，不重复启动。
  exit /b 0
)
if "%RC%"=="20" (
  echo [警告] %LABEL% 127.0.0.1:%PORT% 被其他进程占用，未覆盖。
  exit /b 0
)
if not "%RC%"=="0" (
  echo [警告] %LABEL% 端口检查失败 ^(rc=%RC%^)，已跳过。
  exit /b 0
)
start "CTAmap %LABEL% %PORT%" /min cmd /k "%PY% server\serve.py --port %PORT% --reload --log-file logs\%PORT%.log"
exit /b 0
