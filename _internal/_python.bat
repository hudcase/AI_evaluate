@echo off
rem ============================================================
rem  _python.bat  --  pick a usable Python 3.9+ and export ONTO_PY
rem  Call it from other .bat files, then use %ONTO_PY% as the command.
rem  ONTO_PY carries its own quotes when it is a full path, so paths with
rem  spaces (e.g. "D://Graduate Study//...") survive. Do NOT add extra quotes.
rem  Priority: ONTO_PYTHON env  >  runtime\python  >  py -3.x  >  python
rem  (ASCII only: cmd parses .bat in GBK, non-ASCII here breaks parsing)
rem ============================================================
set "ONTO_PY="
set "ONTO_ROOT=%~dp0.."

if defined ONTO_PYTHON if exist "%ONTO_PYTHON%" set "ONTO_PY="%ONTO_PYTHON%""
if defined ONTO_PY goto :done

if exist "%ONTO_ROOT%\runtime\python\python.exe" set "ONTO_PY="%ONTO_ROOT%\runtime\python\python.exe""
if defined ONTO_PY goto :done

for %%V in (3.13 3.12 3.11 3.10 3.9) do (
  if not defined ONTO_PY (
    py -%%V -c "import sys" >nul 2>&1 && set "ONTO_PY=py -%%V"
  )
)
if defined ONTO_PY goto :done

py -3 -c "import sys" >nul 2>&1 && set "ONTO_PY=py -3"
if defined ONTO_PY goto :done

python -c "import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>&1 && set "ONTO_PY=python"
if defined ONTO_PY goto :done

echo.
echo   [ERROR] No usable Python 3.9+ found.
echo   Expected one of:
echo     1. runtime\python\python.exe  (bundled, recommended)
echo     2. py -3  (Python launcher installed)
echo     3. python on PATH (3.9 or newer)
echo   Or set ONTO_PYTHON to a full python.exe path.
echo.
exit /b 1

:done
exit /b 0
