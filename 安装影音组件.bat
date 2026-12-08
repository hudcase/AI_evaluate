@echo off
rem Console is forced to UTF-8 so Chinese output from Python is readable
rem in both a real console window and a redirected log file.
chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
echo ============================================================
echo   OntoEval - install media tools
echo   ffmpeg.exe  +  ffprobe.exe  +  face detection model (YuNet)
echo   Both are optional: without them, audio extraction / frame
echo   grabbing / face masking are reported as blocked, nothing else.
echo ============================================================
echo.
call "_internal\_python.bat"
if errorlevel 1 goto :fail
echo   Interpreter: %ONTO_PY%
echo.
%ONTO_PY% "_internal\install_tools.py" %*
echo.
pause
exit /b 0

:fail
echo   [ERROR] no usable python found.
pause
exit /b 1
