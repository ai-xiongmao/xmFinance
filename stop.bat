@echo off
chcp 936 >nul
set PYTHONUTF8=0
set PYTHONIOENCODING=gbk:replace
cd /d %~dp0
rem ============================================================
rem 停止后端 API / 采集进程，并清理被杀进程留下的状态
rem 用法：stop.bat             停全部（会先确认）
rem       stop.bat --yes       不问，直接停
rem       stop.bat --status    只看谁在跑，不动手
rem       stop.bat api         只停 API
rem       stop.bat sync        只停采集（先优雅，15 秒不退才强杀）
rem 说明：采集进程会先收到 stop.flag，跑到两只票之间才退出，
rem       不会把正在写的 Parquet 分片打断；API 是只读的，直接结束。
rem 注意：本文件必须保存为 GBK(cp936)；另存为 UTF-8 后 cmd 会解析错位
rem ============================================================

.venv\Scripts\python.exe scripts\stop.py %*
set "RC=%ERRORLEVEL%"

rem 双击运行时（cmd /c "stop.bat"）停住窗口看结果；从已有终端调用直接返回
rem find 必须用系统绝对路径：Git Bash 的 usr\bin 里也有个 find.exe，会抢在前面
echo %cmdcmdline% | %SystemRoot%\System32\find.exe /i "stop.bat" >nul
if not errorlevel 1 pause

exit /b %RC%
