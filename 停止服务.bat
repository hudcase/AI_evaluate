@echo off
rem Console is forced to UTF-8 so Chinese output from Python is readable
rem in both a real console window and a redirected log file.
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
echo Stopping OntoEval ...
call "_internal\_python.bat"
if errorlevel 1 (
  echo   [ERROR] no python found, nothing stopped.
  pause
  exit /b 1
)
%ONTO_PY% "_internal\launcher.py" stop
echo.
pause
