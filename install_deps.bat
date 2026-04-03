@echo off
setlocal
chcp 936 >nul
cd /d "%~dp0"

set "PY_CMD="
where python >nul 2>&1
if %errorlevel%==0 set "PY_CMD=python"
if not defined PY_CMD (
  where py >nul 2>&1
  if %errorlevel%==0 set "PY_CMD=py -3"
)

if not defined PY_CMD (
  echo ???? Python????? Python 3 ??? PATH?
  pause
  exit /b 1
)

if not exist requirements.txt (
  echo ??? requirements.txt??????
  pause
  exit /b 1
)

echo ??????%PY_CMD%
echo.
echo [1/3] ?? pip...
%PY_CMD% -m pip install --upgrade pip
if errorlevel 1 goto :fail

echo [2/3] ??????...
%PY_CMD% -m pip install -r requirements.txt
if errorlevel 1 goto :fail

echo [3/3] ???????
echo.
echo ??????start.bat
pause
exit /b 0

:fail
echo.
echo ????????????? pip ???????
pause
exit /b 1
