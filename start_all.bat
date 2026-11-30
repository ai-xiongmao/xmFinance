@echo off
chcp 936 >nul
set PYTHONUTF8=0
set PYTHONIOENCODING=gbk:replace
cd /d %~dp0
rem ============================================================
rem 一键启动：后端 API + 采集守护
rem 两个独立控制台窗口、两个独立进程，互不影响：
rem   - 任一窗口崩了或被 Ctrl+C，另一个照跑
rem   - 关掉哪个窗口就只停哪个
rem   - 重复双击不会起第二个实例，已在跑的一方自动跳过
rem 用法：start_all.bat              两个都起
rem       start_all.bat api          只起 API
rem       start_all.bat sync         只起采集
rem       start_all.bat --status     只看谁在跑，不动手
rem       start_all.bat --dry-run    只打印将要做什么
rem       start_all.bat --port 9000  指定 API 端口
rem 停止：stop.bat（两个一起停）
rem 说明：提示文字一律用 ASCII —— bat 里的中文提示在非 936 控制台下会乱码，
rem       中文说明统一交给 launch.py 输出（那边编码是可控的）。
rem 注意：本文件必须保存为 GBK(cp936)；另存为 UTF-8 后 cmd 会解析错位
rem ============================================================

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo [ERROR] .venv\Scripts\python.exe not found.
  echo   create it: python -m venv .venv ^&^& .venv\Scripts\python.exe -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

.venv\Scripts\python.exe scripts\launch.py %*
set "RC=%ERRORLEVEL%"

rem 双击运行时（cmd /c "start_all.bat"）留住窗口看结果；从已有终端调用直接返回
rem find / timeout 都要系统绝对路径：Git Bash 的 usr\bin 里有同名程序会抢在前面
echo %cmdcmdline% | %SystemRoot%\System32\find.exe /i "start_all.bat" >nul
if errorlevel 1 exit /b %RC%

echo.
if "%RC%"=="0" (
  echo This window closes in 10s, or press any key.
  "%SystemRoot%\System32\timeout.exe" /t 10
) else (
  pause
)
exit /b %RC%
