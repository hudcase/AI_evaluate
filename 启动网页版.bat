@echo off
rem Console is forced to UTF-8 so Chinese output from Python is readable
rem in both a real console window and a redirected log file.
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
echo ============================================================
echo   OntoEval - Web mode
echo   Starts the backend and opens your default browser.
echo   Keep this window open; closing it stops the service.
echo ============================================================
echo.
call "_internal\_python.bat"
if errorlevel 1 goto :fail
echo   Interpreter: %ONTO_PY%
echo.
%ONTO_PY% "_internal\launcher.py" web
if errorlevel 1 goto :fail
goto :end

:fail
echo.
echo   Startup failed. Run this for a diagnosis:
echo     %ONTO_PY% "_internal\launcher.py" doctor
echo.
pause
exit /b 1

:end
exit /b 0
