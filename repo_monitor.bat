@echo off
cd /d "%~dp0"
python "repo_monitor.py" %*
:wait
set "tmp="
set /p "tmp=Press Enter to close..."
if not "%tmp%"=="" goto wait