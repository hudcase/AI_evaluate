@echo off
rem ============================================================
rem  install_mysql_service.bat -- register the local MySQL as a
rem  Windows service so it survives any session/job cleanup.
rem  Must be run as Administrator (right-click -> Run as admin).
rem  ASCII only: cmd parses .bat in GBK, non-ASCII breaks it.
rem ============================================================
chcp 65001 >nul 2>&1
setlocal

set "SVC=OntoMySQL"
set "MYSQLD=D:\softwares\others\MySql8.3.0\bin\mysqld.exe"
set "INI=D:\data\my.ini"
set "LOG=%~dp0..\data\logs\install_service.log"
if not exist "%~dp0..\data\logs" mkdir "%~dp0..\data\logs"

echo ==== install %SVC% ====
echo time: %DATE% %TIME%
echo mysqld: %MYSQLD%
echo ini   : %INI%

if not exist "%MYSQLD%" (
  echo [FAIL] mysqld not found: %MYSQLD%
  goto :end
)
if not exist "%INI%" (
  echo [FAIL] ini not found: %INI%
  goto :end
)

net session >nul 2>&1
if errorlevel 1 (
  echo [FAIL] not running as Administrator
  goto :end
)
echo [OK] administrator

sc query %SVC% >nul 2>&1
if not errorlevel 1 (
  echo [INFO] service exists, stop and remove first
  net stop %SVC% >nul 2>&1
  "%MYSQLD%" --remove %SVC% >nul 2>&1
  timeout /t 2 >nul
)

echo [STEP] install service
"%MYSQLD%" --install %SVC% --defaults-file="%INI%"
if errorlevel 1 (
  echo [FAIL] install returned %errorlevel%
  goto :end
)

echo [STEP] set auto start
sc config %SVC% start= auto >nul
sc description %SVC% "MySQL for OntoEval (installed by install_mysql_service.bat)" >nul

echo [STEP] start service
net start %SVC%
if errorlevel 1 (
  echo [FAIL] start failed, check %INI% and datadir permissions
  goto :end
)

echo [OK] service %SVC% is running
sc query %SVC%
:end
echo ==== done ====
endlocal
rem keep window open only when double-clicked without redirection
if "%~1"=="" pause
